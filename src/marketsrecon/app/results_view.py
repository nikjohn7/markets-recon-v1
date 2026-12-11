"""Read-only views over a batch's authoritative results: the results query, the
evidence join and the failures view.

Results come only from the service's own verified loader
(`summary_store.read_completed_batch`), which checks the batch state, every
unit receipt, the publication receipts and the results file before the
strict contract decoder reads it. Every label below is built from structured
fields (codes, roles, rules, outcomes); display strings in the results file
are shown verbatim and never parsed.
"""
from __future__ import annotations

import math
import os
import threading
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from marketsrecon import assemble, results as rc
from marketsrecon.batch_store import JobStore
from marketsrecon.result_projection import failure_client_rows
from marketsrecon.summary_store import read_completed_batch

from marketsrecon.app.errors import classify
from marketsrecon.app.formatting import DASH, fmt_date, fmt_int

PAGE_SIZE = 50
MAX_QUERY = 200
FILTERS = ("all", "review", "conflicts", "uncertain")
SORTS = ("firm", "asset", "view", "confidence", "basis", "review")
VIEWS = ("O", "N", "U", "UNCERTAIN")
VIEW_WORDS = rc.VIEW_WORDS
BASIS_LABELS = {"stated": "Stated", "inferred": "Inferred", "forecast_delta": "Forecast"}
BANDS = ("High", "Medium", "Low")
REVIEW_LABELS = {"strong_review": "Strong review", "review": "Review"}
SEVERITY_LABELS = {"strong_review": "Strong review", "review": "Review", "info": "Info"}
SEVERITY_RANK = {"strong_review": 0, "review": 1, "info": 2}
REVIEW_RANK = {"strong_review": 2, "review": 1, "none": 0}
VIEW_RANK = {view: index for index, view in enumerate(VIEWS)}
ORIGIN_LABELS = {"markdown": "From the Markdown text", "pdf": "From the PDF pages"}
ROW_ORIGIN_LABELS = {"markdown": "Markdown", "pdf": "PDF", "both": "Markdown and PDF"}
PAGE_OUTCOMES = {
    "confirmed": "Page confirmed in the PDF",
    "added": "Page added from the PDF",
    "ambiguous": "Quote is on several PDF pages; page removed",
    "not_found": "Not text-verified",
    "pdf_read": "Read from the PDF page",
    "no_pdf": "No PDF supplied",
    "not_checked": "Page not checked",
}
VISUAL_MATCH = "Matched on the page image (chart or table), not in the PDF text."
CHECKER_DOUBTS = {
    "supports_view": "Checker doubt: direction",
    "forward_looking": "Checker doubt: stance",
    "asset_match": "Checker doubt: asset scope",
}
UNRESOLVED_TEXT = "Unresolved. A person should decide; record it in the exported spreadsheet."
READ_ONLY_NOTE = "Results are read-only here. Record review decisions in the exported spreadsheet."
# Source failures that fail a whole document (the batch marks the source failed).
DOCUMENT_FAILURE_CODES = frozenset({"ingest_error", "engine_error", "json_parse_error", "checker_error"})
FAILURE_STEPS = {"ingest": "Ingest", "extraction": "Analyze"}
_NUMBER_WORDS = {2: "Two", 3: "Three", 4: "Four", 5: "Five", 6: "Six", 7: "Seven", 8: "Eight", 9: "Nine"}


def view_word(view: str | None) -> str:
    return VIEW_WORDS.get(view or "", DASH)


def badge_view(view: str | None) -> str:
    """The view as the view-badge macro takes it: O, N, U or ? for UNCERTAIN."""
    return view if view in ("O", "N", "U") else "?"


def _pages_text(pages: tuple[int, ...]) -> str:
    return f"p. {pages[0]}" if len(pages) == 1 else "pp. " + ", ".join(str(page) for page in pages)


def _count_word(count: int) -> str:
    return _NUMBER_WORDS.get(count, fmt_int(count))


# --------------------------------------------------------------------------- #
# Loading and indexing
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class SourceLink:
    """Where a document version's frozen input can be opened."""

    source_id: str
    has_pdf: bool


class ResultsIndex:
    """The validated results file with the lookups the pages need."""

    def __init__(self, data: rc.ResultsFile):
        self.data = data
        self.passages = {item.passage_id: item for item in data.passages}
        self.passages_by_call = {item.call_id: item for item in data.passages}
        self.calls = {item.call_id: item for item in data.validated_calls}
        self.candidates = {item.candidate_id: item for item in data.candidates}
        self.documents = {item.document_version_id: item for item in data.documents}
        self.decisions = {item.decision_id: item for item in data.decisions}
        self.results = {item.result_id: item for item in data.results}
        self.failures_by_call: dict[str, rc.Failure] = {}
        for failure in data.failures:
            if failure.call_id and failure.call_id not in self.failures_by_call:
                self.failures_by_call[failure.call_id] = failure
        self.labels = rc.result_labels(data)
        self.conflicts = {result.result_id for result in data.results if self._has_conflict(result)}
        self.search_text = {result.result_id: self._search_text(result) for result in data.results}
        self.result_documents: dict[str, set[str]] = {}
        for result in data.results:
            for passage_id in result.passage_ids:
                document = self.passages[passage_id].document_version_id
                self.result_documents.setdefault(document, set()).add(result.result_id)

    def _has_conflict(self, result: rc.AuthoritativeResult) -> bool:
        """A decision in the result's lineage whose input rows hold more than one view."""
        for decision_id in result.lineage.decision_ids:
            decision = self.decisions.get(decision_id)
            if decision is not None and len({member.view for member in decision.members}) > 1:
                return True
        return False

    def _search_text(self, result: rc.AuthoritativeResult) -> str:
        parts = [result.firm, result.sub_asset_class, result.asset_class, result.asset_class_category]
        parts.extend(" ".join(self.passages[pid].spans) for pid in result.passage_ids)
        return "\n".join(parts).casefold()


_CACHE: dict[str, tuple[tuple, ResultsIndex]] = {}
_CACHE_LOCK = threading.Lock()


def load_index(job_dir: Path) -> ResultsIndex:
    """Verify the finished batch and index its results; cached while the results file is unchanged."""
    results_path = job_dir / "reconciled" / "results.json"
    try:
        stat = os.stat(results_path)
        key = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
    except OSError:
        key = None
    with _CACHE_LOCK:
        cached = _CACHE.get(str(job_dir))
        if key is not None and cached is not None and cached[0] == key:
            return cached[1]
    try:
        verified = read_completed_batch(JobStore(job_dir))
    except Exception as exc:
        raise classify(exc) from exc
    index = ResultsIndex(verified.results)
    if key is not None:
        with _CACHE_LOCK:
            _CACHE[str(job_dir)] = (key, index)
    return index


def source_links(plan) -> dict[str, SourceLink]:
    """Source ID to its frozen inputs, from the frozen plan's manifest."""
    return {source.source_id: SourceLink(source.source_id, source.pdf_file is not None or source.pdf_only)
            for source in plan.manifest.sources}


# --------------------------------------------------------------------------- #
# Results query
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Query:
    filter: str = "all"
    q: str = ""
    sort: str = "firm"
    descending: bool = False
    page: int = 1
    firm: str = ""
    asset: str = ""
    view: str = ""
    review: str = ""
    reason: str = ""
    band: str = ""
    basis: str = ""
    origin: str = ""

    @classmethod
    def parse(cls, params) -> Query:
        """Read query parameters; unknown or malformed values fall back to the defaults."""
        def text(name: str) -> str:
            value = params.get(name) or ""
            return value.strip()[:MAX_QUERY] if isinstance(value, str) else ""

        sort = text("sort")
        descending = sort.startswith("-")
        sort = sort.lstrip("-")
        if sort not in SORTS:
            sort, descending = "firm", False
        page_text = text("page")
        page = int(page_text) if page_text.isdigit() and 0 < len(page_text) <= 6 else 1
        chosen = text("filter")
        return cls(
            filter=chosen if chosen in FILTERS else "all", q=text("q"), sort=sort, descending=descending,
            page=max(page, 1), firm=text("firm"), asset=text("asset"),
            view=text("view") if text("view") in VIEWS else "",
            review=text("review") if text("review") in ("strong_review", "review", "none") else "",
            reason=text("reason") if text("reason") in rc.REVIEW_REASONS else "",
            band=text("band") if text("band") in BANDS else "",
            basis=text("basis") if text("basis") in BASIS_LABELS else "",
            origin=text("origin") if text("origin") in ROW_ORIGIN_LABELS else "",
        )

    @property
    def sort_param(self) -> str:
        return ("-" if self.descending else "") + self.sort

    def state(self, **changes) -> dict[str, str]:
        """Non-default query parameters, with `changes` applied, for links and hidden fields."""
        values = {
            "filter": self.filter, "q": self.q, "sort": self.sort_param, "page": str(self.page),
            "firm": self.firm, "asset": self.asset, "view": self.view, "review": self.review,
            "reason": self.reason, "band": self.band, "basis": self.basis, "origin": self.origin,
        }
        values.update({key: "" if value is None else str(value) for key, value in changes.items()})
        defaults = {"filter": "all", "sort": "firm", "page": "1"}
        return {key: value for key, value in values.items() if value and defaults.get(key) != value}

    @property
    def narrowed(self) -> bool:
        return bool(self.q or self.firm or self.asset or self.view or self.review or self.reason
                    or self.band or self.basis or self.origin or self.filter != "all")


@dataclass(frozen=True)
class PageLink:
    href: str
    label: str
    aria_label: str
    kind: str  # "page" (a rendered PDF page) or "document" (the frozen Markdown)


@dataclass(frozen=True)
class Row:
    result_id: str
    firm: str
    sub_asset_class: str
    asset_class: str
    view: str
    badge: str
    confidence: int
    basis: str
    review_status: str
    quote: str
    document_title: str
    link: PageLink | None
    place: str
    hints: tuple[str, ...]


@dataclass(frozen=True)
class ResultsPage:
    rows: tuple[Row, ...]
    total: int
    matched: int
    counts: dict[str, int]
    page: int
    pages: int
    first: int
    last: int
    firms: tuple[str, ...]
    asset_classes: tuple[str, ...]
    reasons: tuple[str, ...]


def _matches_selects(index: ResultsIndex, result: rc.AuthoritativeResult, query: Query) -> bool:
    if query.firm and result.firm != query.firm:
        return False
    if query.asset and result.asset_class != query.asset:
        return False
    if query.view and result.view != query.view:
        return False
    if query.review and result.review_status != query.review:
        return False
    if query.reason and not any(reason.code == query.reason for reason in result.review_reasons):
        return False
    if query.band and result.band != query.band:
        return False
    if query.basis and result.basis != query.basis:
        return False
    if query.origin and result.evidence_origin != query.origin:
        return False
    if query.q and query.q.casefold() not in index.search_text[result.result_id]:
        return False
    return True


def _in_filter(index: ResultsIndex, result: rc.AuthoritativeResult, name: str) -> bool:
    if name == "review":
        return result.review_status != "none"
    if name == "conflicts":
        return result.result_id in index.conflicts
    if name == "uncertain":
        return result.view == "UNCERTAIN"
    return True


def _sort_key(sort: str):
    if sort == "asset":
        return lambda result: (result.sub_asset_class.casefold(), result.firm_key, result.output_ordinal)
    if sort == "view":
        return lambda result: (VIEW_RANK.get(result.view, 9), result.firm_key, result.output_ordinal)
    if sort == "confidence":
        return lambda result: (result.confidence, result.firm_key, result.output_ordinal)
    if sort == "basis":
        return lambda result: (BASIS_LABELS.get(result.basis, ""), result.firm_key, result.output_ordinal)
    if sort == "review":
        return lambda result: (REVIEW_RANK.get(result.review_status, 0), result.firm_key, result.output_ordinal)
    return lambda result: (result.firm_key, result.output_ordinal)


def page_link(bid: str, index: ResultsIndex, links: dict[str, SourceLink], passage: rc.Passage) -> PageLink | None:
    """The "Open page" link for a passage, or the document link for a Markdown passage; None without either."""
    document = index.documents.get(passage.document_version_id)
    if document is None:
        return None
    source = links.get(document.source_id)
    if source is None:
        return None
    pages = passage.locator.pages
    verified = passage.match_basis in ("whole_page", "columns", "pdf_read")
    if verified and source.has_pdf and (document.pdf_sha256 or document.source_type == "pdf") and pages:
        page = pages[0]
        if document.pdf_page_count is None or page <= document.pdf_page_count:
            return PageLink(f"/batches/{bid}/sources/{source.source_id}/pages/{page}.png", f"p. {page}",
                            f"Open page {page} of {document.title} (new tab)", "page")
    if passage.evidence_origin == "markdown" and (passage.spans or passage.locator.region_label):
        return PageLink(f"/batches/{bid}/sources/{source.source_id}/document?passage={passage.passage_id}",
                        "Open document", f"Open {document.title} (new tab)", "document")
    return None


def _place(passage: rc.Passage) -> str:
    """The page or section a passage cites, for headings and table cells."""
    if passage.locator.pages:
        return _pages_text(passage.locator.pages)
    if passage.locator.region_label:
        return passage.locator.region_label
    return ""


def checker_lines(checker: rc.CheckerFields) -> list[str]:
    if checker.status == "confirmed":
        return ["Checker: confirmed"]
    if checker.status == "off":
        return ["Checker: off"]
    if checker.status == "missing":
        return ["Checker doubt: not checked"]
    return [CHECKER_DOUBTS[name] for name in checker.unclear_fields if name in CHECKER_DOUBTS]


def _row(bid: str, index: ResultsIndex, links: dict[str, SourceLink], result: rc.AuthoritativeResult) -> Row:
    passages = [index.passages[pid] for pid in result.passage_ids]
    first = passages[0] if passages else None
    hints: list[str] = []
    link = None
    place = ""
    quote = ""
    title = ""
    if first is not None:
        quote = " ... ".join(first.spans)
        document = index.documents.get(first.document_version_id)
        title = document.title if document else first.source_title
        link = page_link(bid, index, links, first)
        place = _place(first)
        if first.locator.region_label and first.locator.pages:
            hints.append(first.locator.region_label)
        if first.page_outcome == "no_pdf":
            hints.append(PAGE_OUTCOMES["no_pdf"])
        if first.checker.status != "confirmed":
            hints.extend(line for line in checker_lines(first.checker) if line.startswith("Checker doubt"))
    if any(reason.code == "near_leaf_merged" for reason in result.review_reasons):
        hints.append("Merged from related assets")
    if result.resolution.status == "unresolved":
        hints.append(f"Unresolved · {fmt_int(len(passages))} passage{'s' if len(passages) != 1 else ''}")
    return Row(
        result.result_id, result.firm, result.sub_asset_class, result.asset_class, result.view,
        badge_view(result.view), result.confidence, BASIS_LABELS.get(result.basis, result.basis),
        result.review_status, quote, title, link, place, tuple(hints),
    )


def query_results(bid: str, index: ResultsIndex, links: dict[str, SourceLink], query: Query) -> ResultsPage:
    """Filter, search, sort and page the results. Segment counts follow the selects and search."""
    everything = index.data.results
    selected = [result for result in everything if _matches_selects(index, result, query)]
    counts = {name: sum(_in_filter(index, result, name) for result in selected) for name in FILTERS}
    matched = [result for result in selected if _in_filter(index, result, query.filter)]
    matched.sort(key=_sort_key(query.sort), reverse=query.descending)
    pages = max(1, math.ceil(len(matched) / PAGE_SIZE))
    page = min(query.page, pages)
    start = (page - 1) * PAGE_SIZE
    shown = matched[start:start + PAGE_SIZE]
    reasons = sorted({reason.code for result in everything for reason in result.review_reasons
                      if reason.severity != "info"})
    return ResultsPage(
        rows=tuple(_row(bid, index, links, result) for result in shown), total=len(everything),
        matched=len(matched), counts=counts, page=page, pages=pages,
        first=start + 1 if shown else 0, last=start + len(shown),
        firms=tuple(sorted({result.firm for result in everything}, key=str.casefold)),
        asset_classes=tuple(sorted({result.asset_class for result in everything}, key=str.casefold)),
        reasons=tuple(reasons),
    )


def page_numbers(page: int, pages: int) -> list[int | None]:
    """Page buttons: first, last, and the current page's neighbours; None marks a gap."""
    wanted = sorted({1, pages, page - 1, page, page + 1} & set(range(1, pages + 1)))
    numbers: list[int | None] = []
    for number in wanted:
        if numbers and numbers[-1] is not None and number - numbers[-1] > 1:
            numbers.append(None)
        numbers.append(number)
    return numbers


def header_line(index: ResultsIndex, documents: int, failed_documents: int) -> str:
    """"1,846 results from 101 of 104 documents · 214 need review · 3 documents failed"."""
    total = len(index.data.results)
    used = len(index.result_documents)
    line = f"{fmt_int(total)} result{'s' if total != 1 else ''} from {fmt_int(used)} of {fmt_int(documents)} documents"
    review = sum(result.review_status != "none" for result in index.data.results)
    if review:
        line += f" · {fmt_int(review)} need{'s' if review == 1 else ''} review"
    if failed_documents:
        line += f" · {fmt_int(failed_documents)} document{'s' if failed_documents != 1 else ''} failed"
    return line


# --------------------------------------------------------------------------- #
# Evidence panel
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ReasonView:
    severity: str
    label: str
    code: str
    text: str


@dataclass(frozen=True)
class Card:
    label: str
    superseded: bool
    view: str | None
    badge: str | None
    head: str
    quote: str
    facts: tuple[str, ...]
    link: PageLink | None
    failure_code: str | None = None


@dataclass(frozen=True)
class Evidence:
    result_id: str
    result_version: str
    label: str
    firm: str
    sub_asset_class: str
    asset_line: str
    view: str
    badge: str
    confidence: int
    basis: str
    review_status: str
    decision_line: str | None
    unresolved: bool
    reasoning: str
    reasons: tuple[ReasonView, ...]
    cards: tuple[Card, ...] = field(default=())


def _document_date(document: rc.DocumentVersion | None) -> str:
    if document is None:
        return ""
    if document.date_iso:
        return fmt_date(document.date_iso)
    return document.date_text


def _facts(passage: rc.Passage) -> list[str]:
    facts: list[str] = []
    locator = passage.locator
    if locator.region_label and locator.pages:
        facts.append(locator.region_label)
    facts.append(ORIGIN_LABELS.get(passage.evidence_origin, passage.evidence_origin))
    found = locator.found_pages or locator.pages
    where = f" on {_pages_text(found[:1])}" if found else ""
    if passage.quote_match == "exact":
        facts.append(f"Found word for word{where}")
    elif passage.quote_match in ("normalized", "subsequence", "key_tokens"):
        facts.append(f"Found with minor differences{where}")
    elif passage.quote_match == "visual":
        facts.append(VISUAL_MATCH)
    else:
        facts.append("Not matched")
    if passage.page_outcome == "corrected":
        before = f"p. {locator.cited_pages[0]}" if locator.cited_pages else "the cited page"
        after = f"p. {found[0]}" if found else "the found page"
        facts.append(f"Page corrected from {before} to {after}")
    elif passage.page_outcome in PAGE_OUTCOMES:
        facts.append(PAGE_OUTCOMES[passage.page_outcome])
    facts.extend(checker_lines(passage.checker))
    return facts


def _card(bid: str, index: ResultsIndex, links: dict[str, SourceLink], passage: rc.Passage, *,
          superseded: bool, result_view: str) -> Card:
    document = index.documents.get(passage.document_version_id)
    call = index.calls.get(passage.call_id)
    candidate = index.candidates.get(call.candidate_id) if call else None
    view = candidate.view if candidate else None
    show_view = superseded or (view is not None and view != result_view)
    head = " · ".join(part for part in (
        document.title if document else passage.source_title, _document_date(document), _place(passage)) if part)
    failure = index.failures_by_call.get(passage.call_id) if superseded else None
    return Card(
        label="Superseded" if superseded else "Kept", superseded=superseded,
        view=view if show_view else None, badge=badge_view(view) if show_view else None,
        head=head, quote=" ... ".join(passage.spans), facts=tuple(_facts(passage)),
        link=page_link(bid, index, links, passage), failure_code=failure.reason_code if failure else None,
    )


def _decision_line(index: ResultsIndex, result: rc.AuthoritativeResult) -> str | None:
    """One line for a conflicting-view decision, built from its kind, rule and members."""
    flagged = " Flagged for review." if result.review_status != "none" else ""
    for decision_id in result.lineage.decision_ids:
        decision = index.decisions.get(decision_id)
        if decision is None or len({member.view for member in decision.members}) < 2:
            continue
        if decision.kind not in rc.RULE_DECISION_KINDS and decision.kind != "reconcile_exact_precedence":
            continue
        documents: set[str] = set()
        for member in decision.members:
            for call_id in member.call_ids:
                passage = index.passages_by_call.get(call_id)
                if passage is not None:
                    documents.add(passage.document_version_id)
        count = len(documents)
        winner = next((member for member in decision.members if member.role == "winner"), None)
        newest = ""
        if winner is not None:
            passage = index.passages_by_call.get(winner.primary_call_id)
            document = index.documents.get(passage.document_version_id) if passage else None
            newest = _document_date(document) or winner.date_display
        rule = decision.rule
        disagree = (f"{_count_word(count)} documents from this firm disagree." if count > 1
                    else "Rows from this firm disagree.")
        if rule == "recency":
            which = "newer" if count == 2 else "newest"
            dated = f" ({newest})" if newest else ""
            return f"{disagree} The {which} one{dated} was kept.{flagged}"
        if rule == "recency_majority_view":
            dated = f" ({newest})" if newest else ""
            return (f"{disagree} The newest document{dated} was used, and its most common view, "
                    f"{view_word(result.view)}, was kept.{flagged}")
        if rule == "majority_view":
            return f"{disagree} The most common view, {view_word(result.view)}, was kept.{flagged}"
        if rule in ("two_row_conflict", "recency_two_row_conflict"):
            return f"Two rows from this firm disagree. Marked Uncertain with both rows' evidence.{flagged}"
        if rule in ("majority_tie", "recency_majority_tie"):
            return f"{disagree} No view is the most common, so it is marked Uncertain.{flagged}"
        if rule in ("basis", "confidence"):
            stronger = "basis" if rule == "basis" else "confidence"
            return f"{disagree} The row with the stronger {stronger} was kept.{flagged}"
    return None


def _reasons(result: rc.AuthoritativeResult) -> tuple[ReasonView, ...]:
    ordered = sorted(result.review_reasons, key=lambda reason: SEVERITY_RANK.get(reason.severity, 9))
    return tuple(ReasonView(reason.severity, SEVERITY_LABELS.get(reason.severity, reason.severity), reason.code,
                            reason.display_text) for reason in ordered)


def evidence(bid: str, index: ResultsIndex, links: dict[str, SourceLink], result_id: str) -> Evidence | None:
    """The evidence panel for one result: kept passages, then superseded ones from lineage."""
    result = index.results.get(result_id)
    if result is None:
        return None
    cards = [_card(bid, index, links, index.passages[pid], superseded=False, result_view=result.view)
             for pid in result.passage_ids]
    kept_calls = {index.passages[pid].call_id for pid in result.passage_ids}
    for call_id in result.lineage.displaced_call_ids:
        passage = index.passages_by_call.get(call_id)
        if passage is not None and call_id not in kept_calls:
            cards.append(_card(bid, index, links, passage, superseded=True, result_view=result.view))
    first = index.passages[result.passage_ids[0]] if result.passage_ids else None
    reasoning = result.display.reasoning or (first.reasoning if first else "")
    return Evidence(
        result_id=result.result_id, result_version=result.result_version, label=index.labels.get(result.result_id, ""),
        firm=result.firm, sub_asset_class=result.sub_asset_class,
        asset_line=" · ".join(part for part in (result.asset_class, result.sub_asset_class) if part),
        view=result.view, badge=badge_view(result.view), confidence=result.confidence,
        basis=BASIS_LABELS.get(result.basis, result.basis), review_status=result.review_status,
        decision_line=_decision_line(index, result), unresolved=result.resolution.status == "unresolved",
        reasoning=reasoning, reasons=_reasons(result), cards=tuple(cards),
    )


# --------------------------------------------------------------------------- #
# Failures
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class FailedDocument:
    source_id: str
    firm: str
    title: str
    unit_id: str
    step: str
    reason: str
    detail: str
    code: str
    next_step: str
    outcome: str
    outcome_note: str


@dataclass(frozen=True)
class DroppedReason:
    label: str
    code: str
    rows: int


@dataclass(frozen=True)
class DroppedExample:
    firm: str
    title: str
    sub_asset_class: str
    view: str | None
    badge: str | None
    code: str


@dataclass(frozen=True)
class FailuresView:
    ready: bool
    documents: tuple[FailedDocument, ...]
    dropped_total: int | None
    dropped: tuple[DroppedReason, ...]
    examples: tuple[DroppedExample, ...]
    spreadsheet_rows: int | None


def _step(failure: rc.Failure) -> str:
    if failure.reason_code == "checker_error":
        return "Check"
    return FAILURE_STEPS.get(failure.stage, DASH)


def _next_step(code: str) -> str:
    if code == "ingest_error":
        return "Fix the file and include it in a new batch."
    return "Include it in a new batch."


def _titles(index: ResultsIndex, documents: set[str], limit: int = 2) -> str:
    titles = sorted({index.documents[doc].title for doc in documents if doc in index.documents}, key=str.casefold)
    shown = ", ".join(titles[:limit])
    return shown + (f" and {fmt_int(len(titles) - limit)} more" if len(titles) > limit else "")


def failures_view(plan, status, index: ResultsIndex | None) -> FailuresView:
    """Documents that failed and dropped evidence; before outputs exist, the failed sources only."""
    units = {source_id: unit.unit_id for unit in plan.units for source_id in unit.source_ids}
    sources = {source.source_id: source for source in plan.manifest.sources}
    failed_ids = [item.source_id for item in status.sources if item.status == "failed"] if status else []
    if index is None:
        documents = tuple(
            FailedDocument(sid, sources[sid].firm if sid in sources else DASH, sources[sid].source if sid in sources else sid,
                           units.get(sid, DASH), DASH, DASH, "", "", "Include it in a new batch.", DASH, "")
            for sid in failed_ids)
        return FailuresView(False, documents, None, (), (), None)

    data = index.data
    by_source: dict[str, rc.Failure] = {}
    for failure in data.failures:
        if failure.reason_code in DOCUMENT_FAILURE_CODES and failure.source_ref not in by_source:
            by_source[failure.source_ref] = failure
    firm_documents: dict[str, set[str]] = {}
    for document_id, result_ids in index.result_documents.items():
        for result_id in result_ids:
            firm_documents.setdefault(index.results[result_id].firm_key, set()).add(document_id)
    ordered = failed_ids or list(by_source)
    documents = []
    for sid in ordered:
        failure = by_source.get(sid)
        source = sources.get(sid)
        version = next((doc for doc in data.documents if doc.source_id == sid), None)
        firm = source.firm if source else (failure.firm if failure else DASH)
        title = (version.title if version else None) or (source.source if source else sid)
        code = failure.reason_code if failure else ""
        reason, _ = assemble.client_failure_label(code) if code else (DASH, "")
        kept = version is not None and version.document_version_id in index.result_documents
        firm_key = version.firm_key if version else (failure.firm if failure else "")
        others = set(firm_documents.get(firm_key, set())) - ({version.document_version_id} if version else set())
        if kept:
            outcome = "Some results kept from this document."
        else:
            outcome = "Failed completely: no results from this document."
        if others:
            note = f"This firm still has results from {_titles(index, others)}."
        else:
            note = "This firm has no results from this batch."
        documents.append(FailedDocument(
            sid, firm, title, units.get(sid, DASH), _step(failure) if failure else DASH, reason,
            failure.message if failure else "", code, _next_step(code), outcome, note,
        ))

    dropped = [failure for failure in data.failures
               if failure.reason_code not in DOCUMENT_FAILURE_CODES and not failure.evidence_retained
               and failure.reason_code not in assemble._CLIENT_FILE_EXCLUDED_CODES]
    dropped.sort(key=lambda failure: assemble.client_failure_rank(failure.reason_code))
    counts = Counter(failure.reason_code for failure in dropped)
    reasons = tuple(DroppedReason(assemble.client_failure_label(code)[0], code, rows)
                    for code, rows in sorted(counts.items(), key=lambda item: (-item[1], item[0])))
    examples = []
    for failure in dropped[:3]:
        document = index.documents.get(failure.document_version_id) if failure.document_version_id else None
        examples.append(DroppedExample(
            failure.firm, document.title if document else failure.source_display, failure.sub_asset_class,
            failure.view, badge_view(failure.view) if failure.view else None, failure.reason_code,
        ))
    rows, _ = failure_client_rows(data)
    return FailuresView(True, tuple(documents), len(dropped), reasons, tuple(examples), len(rows))


def calls_line(calls_used: int | None, call_limit: int | None) -> str:
    """"2,310 of 6,000 calls used"."""
    if calls_used is None:
        return f"{DASH} calls used"
    if call_limit is None:
        return f"{fmt_int(calls_used)} calls used"
    return f"{fmt_int(calls_used)} of {fmt_int(call_limit)} calls used"
