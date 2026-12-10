"""Deterministic evidence checks and confidence scoring."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

from marketsrecon.schemas import CandidateCall, CheckVerdict
from marketsrecon.taxonomy import Taxonomy


HARD_FAILURE_TAXONOMY = "taxonomy_no_match"
HARD_FAILURE_QUOTE = "quote_not_found"
HARD_FAILURE_VISUAL_LOCATOR = "visual_locator_missing"
HARD_FAILURE_EVIDENCE = "evidence_check_failed"
HARD_FAILURE_MATERIALITY = "delta_below_materiality"
VISUAL_UNVERIFIED_BY_TEXT = "visual_unverified_by_text"

# Materiality floor for forecast-delta evidence (a house forecast endpoint vs.
# the current level). PROVISIONAL, pending client confirmation - this maps to
# the open client question ("is a forecast
# delta a view at all, and if so what floor?"). Below the floor a forecast_delta
# candidate hard-fails to `delta_below_materiality` (reviewable and reversible -
# never silently dropped, and never converted to `N`: an immaterial move is not
# evidence of neutrality). At/above the floor it may proceed but is capped below
# High and flagged, because "delta-as-view" itself is not yet confirmed.
MATERIALITY_FLOOR_BP = 25
MATERIALITY_FLOOR_PCT = 2.0
FORECAST_DELTA_CAP = 74

# An analyst-style inference (basis: inferred) reads a positioning consequence
# out of macro/thematic prose that never states a position. It is encouraged but
# segregated one full band below stated calls: capped into the middle (Medium)
# band (the band, not a review flag, carries it). Stated calls reach High (>=75); this cap
# lands an inference at 74 = the top of Medium, one band down.
INFERRED_CAP = 74

# A checker `fail` verdict is fatal: the second reader found the evidence does
# not mean what the call claims. Reason codes are per failed question.
CHECKER_FAIL_REASONS = {
    "supports_view": "checker_sign_mismatch",
    "forward_looking": "checker_not_forward_looking",
    "asset_match": "checker_asset_mismatch",
}

# Without full checker confirmation a call cannot reach the High band: the
# rubric arithmetic is unchanged (scores stay comparable across runs), but the
# score is capped just under the High threshold. "High" therefore means "a second model confirmed the evidence
# supports the call".
CHECKER_UNCONFIRMED_CAP = 74

# Rubric v2 call-language weights. These are deterministic, named constants
# tuned against ground truth; the analyzer only supplies the categorical bucket.
CALL_LANGUAGE_POINTS = {
    "explicit_dial": 30,
    "explicit_stance": 26,
    "directional": 19,
    "implied": 12,
    "none": 0,
}

# Rubric v2 checker-strength controls. The checker supplies only the
# categorical `evidence_strength`; arithmetic stays here and is tunable against
# ground truth.
CHECKER_ADEQUATE_DEDUCTION = 4
CHECKER_THIN_CAP = 74

# Read-quality floors: a PDF below MIN_PDF_CHARS_PER_PAGE is likely scanned or
# image-only (its text layer - the quote-check corpus - is unreliable); an HTML
# snapshot below MIN_HTML_SNAPSHOT_CHARS is likely bot-blocked or paywalled.
MIN_PDF_CHARS_PER_PAGE = 200
MIN_HTML_SNAPSHOT_CHARS = 1000

# Multi-span prose evidence (an honest elision joining two real passages) is
# gated deterministically: each span is verified verbatim on its own, but the
# join is bounded so it cannot smuggle a paraphrase or a reversed stitch past
# the check. A lone span keeps the original single-quote contract (no floor).
MAX_PROSE_SPANS = 3
MIN_SPAN_MEANINGFUL_TOKENS = 4

# When the cited page is flagged scrambled (its text layer is column-
# interleaved - see src/ingest.detect_scrambled_page), a correct contiguous
# prose quote of the RENDERED page cannot survive the verbatim check against
# the scrambled snapshot. On those pages only, prose falls back to the same
# key-token overlap used for table/visual evidence. That is a weaker guarantee
# (word order is no longer verified), so the score is capped just below the
# High band and the degradation is recorded (the band carries it; no review flag).
SCRAMBLED_PROSE_CAP = 74
DEGRADED_PROSE_CAP = SCRAMBLED_PROSE_CAP

# Tier 2b quote verification: tolerate only bounded injected extraction noise
# between the quote's own tokens. Every quote token must appear in order, each
# gap may contain at most 15 snapshot-only tokens, and the enclosing window may
# be no wider than 3x the quote length. This recovers rendered-page prose broken
# by column sidebars while still rejecting fabricated or reordered quotes. It is
# weaker than exact/normalized substring matching, so it uses the degraded prose
# cap (the band carries it; no review flag).
SUBSEQUENCE_MAX_NOISE_TOKENS_PER_GAP = 15
SUBSEQUENCE_MAX_WINDOW_MULTIPLE = 3

# Checker evidence-context window (opt-in --checker-context). Hard char cap on
# the surrounding-text window handed to the checker so a wall-of-text page can
# never blow up the prompt. The window is the quote's containing paragraph plus
# one paragraph either side, then trimmed to this cap around the quote.
EVIDENCE_CONTEXT_CHAR_CAP = 1200

# Paragraph boundary in a snapshot: a blank line (a run of whitespace containing
# at least two newlines). Per-page text is joined with "\n\n" in src/ingest, so
# page breaks are also paragraph breaks.
_PARAGRAPH_BREAK = re.compile(r"\n[^\S\n]*\n\s*")
# Formatting a table row as a quote can add connectors and change separators.
# Keep even one-character stance codes, symbols and numeric units as evidence.
_ARTIFACT_TOKEN = re.compile(
    r"(?:[+-][ \t]*)?\d+(?:[.,]\d+)*(?:[ \t]*(?:%|bps?\b))?|[^\W\d_]+"
    r"|(?<!-)-(?=[ \t]*(?:\||$))|[^\w\s-]",
    re.MULTILINE,
)


@dataclass(frozen=True, slots=True)
class EvidenceCheck:
    passed: bool
    reason_code: str = ""
    message: str = ""
    # True when the verbatim prose guarantee was relaxed to key-token overlap
    # because the cited page is scrambled. Both a degraded pass and a degraded
    # failure carry it, so the outcome is always visible to analysts.
    degraded: bool = False
    # True when table/visual evidence is on a print-captured / visual-heavy page
    # whose rendered dial/grid tokens are not present in the snapshot text. This
    # is not a deterministic pass; it routes the candidate to checker visual
    # review instead of hard-failing on the text snapshot.
    visual_unverified_by_text: bool = False
    # Prose quote verification tier for audit: exact, normalized, subsequence,
    # visual, or key_tokens for legacy degraded scrambled/OCR fallback.
    quote_match: str = ""


@dataclass(frozen=True, slots=True)
class EvidenceContext:
    """Deterministic routing of a candidate's evidence-context window.

    route:
      "clean"    - the quote sits on a trustworthy page; `text` is the
                   surrounding snapshot window (containing paragraph +/- one).
      "degraded" - the surrounding text could not be trusted (subsequence match,
                   or the cited page is scrambled/OCR); no text is shipped. The
                   checker should open the page image instead. `cited_page` is
                   the page to open (may be None when the locator names none).
      "none"     - no context attached (non-prose, empty snapshot, or the quote
                   could not be located); the candidate is judged as today.
    """

    route: str
    text: str = ""
    cited_page: int | None = None


class EvidenceFailure(ValueError):
    """A failed evidence check, carrying the human-readable message (not just
    the reason code) so failure rows can explain what happened - e.g. that a
    degraded key-token fallback on a scrambled page also came up empty."""

    def __init__(self, check: EvidenceCheck) -> None:
        super().__init__(check.reason_code)
        self.reason_code = check.reason_code
        self.message = check.message
        self.degraded = check.degraded


class MaterialityFailure(ValueError):
    """A forecast_delta candidate whose move is below the materiality floor.
    Carries the human-readable message (like EvidenceFailure) so the failure row
    states the delta and floor that gated it."""

    def __init__(self, message: str) -> None:
        super().__init__(HARD_FAILURE_MATERIALITY)
        self.reason_code = HARD_FAILURE_MATERIALITY
        self.message = message


class CheckerFailure(ValueError):
    """A checker hard-fail with a diagnosable message.

    In particular, visual-unverified candidates must distinguish "snapshot text
    lacked dial tokens, then the checker looked at the page image and failed it"
    from the old deterministic "tokens not found in snapshot text" gate.
    """

    def __init__(self, reason_code: str, message: str) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code
        self.message = message


@dataclass(frozen=True, slots=True)
class ConfidenceResult:
    candidate: CandidateCall
    confidence: int
    band: str
    review_flag: str
    evidence_check: EvidenceCheck
    # "off" = checker not in play; "confirmed" = all verdicts pass;
    # "unclear" = at least one verdict unclear; "missing" = checker ran for
    # the run but produced no verdict for this candidate (call failed/skipped).
    checker_status: str = "off"
    checker_strength: str = ""
    checker_note: str = ""
    # A basis-driven confidence cap (forecast_delta or inferred), recorded so the
    # output row can explain why the call is held below High. Empty for stated
    # calls.
    cap_reason: str = ""
    call_language_note: str = ""
    # The call-language bucket actually scored (after the explicit_dial-on-prose
    # downgrade), persisted so an analyst can audit the effective grade from the
    # frozen output - not the raw candidate value.
    call_language: str = ""
    # Diagnostic provenance for retained evidence; never used to rescore it.
    checker_unclear_fields: tuple[str, ...] = ()
    call_id: str | None = field(default=None, repr=False, compare=False, metadata={"record": False})


# Dash-like characters (typographic hyphens, en/em/figure dash, horizontal bar,
# minus sign) are folded to a plain hyphen so line-break joining and intra-word
# removal treat them uniformly.
_DASH_VARIANTS = "\u2010\u2011\u2012\u2013\u2014\u2015\u2212"


def normalize_quote_text(value: str, *, preserve_tokens: bool = False) -> str:
    """Normalize source and quote text before deterministic quote matching.

    Folds typographic and PDF-extraction seams SYMMETRICALLY on both quote and
    snapshot so they cannot decide a match: curly quotes, dash variants, the
    soft/line-break hyphen, and intra-word hyphens (a hyphen at a line break is
    joined into the word, so a hyphen's presence in the snapshot is unreliable;
    "AI-related" and "AIrelated" must compare equal in either direction). Exotic
    spaces (NBSP etc.) are already handled by NFKC and the whitespace collapse
    below, so they are not repeated here. Word content and order are untouched,
    so stitched, reordered, or paraphrased quotes still fail. For text chunks,
    preserve_tokens keeps standalone symbols and in-line hyphens because they
    can encode a view, a sign, or a value range.
    """
    text = unicodedata.normalize("NFKC", value)
    text = text.translate(
        str.maketrans(
            {
                "\u2018": "'",
                "\u2019": "'",
                "\u201c": '"',
                "\u201d": '"',
                "\u00ad": None,  # soft hyphen: a discretionary, invisible break
            }
        )
    )
    if not preserve_tokens:
        text = "\n".join(line for line in text.splitlines() if re.search(r"[A-Za-z0-9]", line))
    text = re.sub(f"[{_DASH_VARIANTS}]", "-", text)
    if preserve_tokens:
        # Join only letters separated by a line-break hyphen. Numeric signs
        # and ranges must survive even if a line break interrupts them.
        text = re.sub(r"([^\W\d_])-[ \t]*\n[ \t]*([^\W\d_])", r"\1\2", text)
    else:
        text = re.sub(r"(\w)-\s*\n\s*(\w)", r"\1\2", text)  # hyphen consumed by a line break
    text = re.sub(r"\s+", " ", text)
    if not preserve_tokens:
        text = re.sub(r"(?<=\w)-(?=\w)", "", text)  # intra-word hyphens are unreliable in extractions
    return text.strip()


def snapshot_read_quality(snapshot_text: str, *, page_count: int | None = None) -> bool:
    """Deterministic read-quality signal for the rubric's 10-point row.

    page_count identifies a PDF snapshot (judged per page); None means HTML
    (judged on total extracted length).
    """
    chars = len(snapshot_text.strip())
    if page_count is not None:
        return page_count > 0 and chars / page_count >= MIN_PDF_CHARS_PER_PAGE
    return chars >= MIN_HTML_SNAPSHOT_CHARS


def evidence_passes(
    candidate: CandidateCall,
    snapshot_text: str,
    *,
    scrambled_pages: frozenset[int] = frozenset(),
    ocr_pages: frozenset[int] = frozenset(),
    visual_pages: frozenset[int] = frozenset(),
) -> EvidenceCheck:
    """Validate evidence according to its kind without using model judgment.

    scrambled_pages is the source's set of column-interleaved page numbers; a
    prose call citing one of them falls back to the key-token overlap check.
    """
    snapshot_text = _evidence_corpus(candidate, snapshot_text)
    if not snapshot_text or not snapshot_text.strip():
        return EvidenceCheck(False, HARD_FAILURE_EVIDENCE, "snapshot text is empty")
    if candidate.evidence_kind == "prose":
        cited_page = next(iter(candidate.cited_pages), None)
        check = _prose_evidence_passes(candidate, snapshot_text)
        if check.passed:
            if cited_page is not None and cited_page in scrambled_pages:
                return EvidenceCheck(
                    True,
                    message=f"page p.{cited_page} flagged scrambled; confidence is capped",
                    degraded=True,
                    quote_match=check.quote_match,
                )
            if cited_page is not None and cited_page in ocr_pages:
                return EvidenceCheck(
                    True,
                    message=(
                        f"page p.{cited_page} flagged OCR (image-only or low text layer); "
                        "prose quote check passed on OCR text, but confidence is capped"
                    ),
                    degraded=True,
                    quote_match=check.quote_match,
                )
            return check
        if cited_page is not None and cited_page in ocr_pages:
            return _degraded_prose_evidence_passes(
                candidate,
                snapshot_text,
                cited_page,
                page_issue="OCR",
                message_detail="image-only or low text layer",
            )
        if cited_page is not None and cited_page in scrambled_pages:
            return _degraded_prose_evidence_passes(
                candidate,
                snapshot_text,
                cited_page,
                page_issue="scrambled",
                message_detail="two-column interleave",
            )
        return check
    return _table_or_visual_evidence_passes(
        candidate,
        snapshot_text,
        visual_pages=visual_pages,
    )


def _evidence_corpus(candidate: CandidateCall, snapshot_text: str) -> str:
    """Use the ingest-owned new-text range when a chunk carries prior context."""
    if not candidate.paragraph_chunk:
        return snapshot_text
    start, end = candidate.chunk_char_start, candidate.chunk_char_end
    if start is None or end is None or not 0 <= start <= end <= len(snapshot_text):
        return ""
    return snapshot_text[start:end]


def evidence_context(
    candidate: CandidateCall,
    snapshot_text: str,
    *,
    scrambled_pages: frozenset[int] = frozenset(),
    ocr_pages: frozenset[int] = frozenset(),
) -> EvidenceContext:
    """Route a candidate to a text context window, a visual fallback, or nothing.

    Deterministic - the LLM never judges whether the text is trustworthy. Only
    prose candidates are routed (table/visual evidence already has its own
    visual verification route). The route reuses the quote gate's own matching
    machinery to both classify the quote and locate it:

    - CLEAN (quote_match exact/normalized AND the cited page is not scrambled or
      OCR): extract the containing paragraph plus one either side from the same
      string the quote matched in, bounded to EVIDENCE_CONTEXT_CHAR_CAP.
    - DEGRADED (quote_match subsequence, or the cited page is scrambled/OCR):
      never ship the scrambled text; return the cited page for a visual read.
    - Fail-safe: a non-prose candidate, an empty snapshot, or a quote that
      cannot be located returns route "none" and the candidate is judged as
      today. This never raises.
    """
    if candidate.evidence_kind != "prose":
        return EvidenceContext("none")
    corpus = _evidence_corpus(candidate, snapshot_text)
    if not corpus or not corpus.strip():
        return EvidenceContext("none")

    cited_page = next(iter(candidate.cited_pages), None)
    page_degraded = cited_page is not None and (
        cited_page in scrambled_pages or cited_page in ocr_pages
    )
    if page_degraded:
        # A flagged page routes visual regardless of how the quote matched: even
        # an exact hit sits in column-interleaved / OCR text we must not trust.
        return EvidenceContext("degraded", cited_page=cited_page)

    check = _prose_evidence_passes(candidate, corpus)
    if not check.passed:
        return EvidenceContext("none")
    if check.quote_match in ("exact", "normalized"):
        located = _locate_primary_span(candidate, corpus, check.quote_match)
        if located is None:
            return EvidenceContext("none")
        source, start, end = located
        if candidate.paragraph_chunk and check.quote_match == "exact":
            offset = candidate.chunk_char_start
            source, start, end = snapshot_text, offset + start, offset + end
        window = _extract_context_window(source, start, end)
        return EvidenceContext("clean", text=window) if window else EvidenceContext("none")

    # A subsequence match on an unflagged page: the verbatim guarantee was
    # already relaxed, so the surrounding text is not trustworthy either.
    return EvidenceContext("degraded", cited_page=cited_page)


def _locate_primary_span(
    candidate: CandidateCall, snapshot_text: str, quote_match: str
) -> tuple[str, int, int] | None:
    """Locate the primary (first) span, returning (source_string, start, end).

    For an exact match the span is found in the raw snapshot; for a normalized
    match, in the normalized snapshot (whitespace-collapsed, dehyphenated) - the
    context window is extracted from whichever string the quote matched in.
    Mirrors the first-span search in _spans_in_order (cursor starts at 0)."""
    raw_spans = [span.strip() for span in candidate.evidence_spans if span.strip()]
    if not raw_spans:
        return None
    if quote_match == "exact":
        primary = raw_spans[0]
        index = find_text_quote(snapshot_text, primary) if candidate.paragraph_chunk else snapshot_text.find(primary)
        return (snapshot_text, index, index + len(primary)) if index != -1 else None
    source = normalize_quote_text(snapshot_text, preserve_tokens=candidate.paragraph_chunk)
    primary = normalize_quote_text(raw_spans[0], preserve_tokens=candidate.paragraph_chunk)
    if not primary:
        return None
    index = find_text_quote(source, primary) if candidate.paragraph_chunk else source.find(primary)
    return (source, index, index + len(primary)) if index != -1 else None


def _extract_context_window(source: str, start: int, end: int) -> str:
    """The quote's containing paragraph plus one either side, capped.

    Paragraphs are blank-line separated (a normalized single-line snapshot has
    exactly one paragraph, so the whole line is the window before capping). The
    cap keeps the quote fully covered and centered."""
    paragraphs = _paragraphs(source)
    containing = len(paragraphs) - 1
    for index, (p_start, p_end) in enumerate(paragraphs):
        if p_start <= start <= p_end:
            containing = index
            break
    ctx_start = paragraphs[max(0, containing - 1)][0]
    ctx_end = paragraphs[min(len(paragraphs) - 1, containing + 1)][1]
    ctx_start, ctx_end = _cap_context_window(ctx_start, ctx_end, start, end)
    return source[ctx_start:ctx_end].strip()


def _paragraphs(source: str) -> list[tuple[int, int]]:
    """(start, end) offsets of each blank-line-separated paragraph in source."""
    starts = [0] + [match.end() for match in _PARAGRAPH_BREAK.finditer(source)]
    ends = [match.start() for match in _PARAGRAPH_BREAK.finditer(source)] + [len(source)]
    return list(zip(starts, ends))


def _cap_context_window(
    ctx_start: int, ctx_end: int, quote_start: int, quote_end: int
) -> tuple[int, int]:
    """Shrink [ctx_start, ctx_end] to at most the char cap while still covering
    the quote span, centering the remaining budget on the quote."""
    cap = EVIDENCE_CONTEXT_CHAR_CAP
    if ctx_end - ctx_start <= cap:
        return ctx_start, ctx_end
    if quote_end - quote_start >= cap:
        return quote_start, quote_start + cap
    slack = cap - (quote_end - quote_start)
    new_start = max(ctx_start, quote_start - slack // 2)
    new_end = min(ctx_end, new_start + cap)
    new_start = max(ctx_start, new_end - cap)
    return new_start, new_end


def score_candidate(
    candidate: CandidateCall,
    *,
    taxonomy: Taxonomy,
    snapshot_text: str,
    page_count: int | None = None,
    scrambled_pages: frozenset[int] = frozenset(),
    ocr_pages: frozenset[int] = frozenset(),
    visual_pages: frozenset[int] = frozenset(),
    verdict: CheckVerdict | None = None,
    checker_enabled: bool = False,
    evidence_check_override: EvidenceCheck | None = None,
) -> ConfidenceResult:
    """Return a deterministic score, or raise ValueError for hard failures.

    page_count is the source's PDF page count (None for HTML); it feeds the
    read-quality signal. scrambled_pages are the source's column-interleaved
    pages; a prose call citing one uses the degraded key-token check and is
    capped below High. When checker_enabled, verdict is the second reader's
    categorical answers: any `fail` is a hard failure, and anything short of
    all-pass caps the score below the High band.
    """
    if candidate.taxonomy_match == "none" or not taxonomy.is_valid_label(candidate.sub_asset_class):
        raise ValueError(HARD_FAILURE_TAXONOMY)

    evidence_check = evidence_check_override or evidence_passes(
        candidate,
        snapshot_text,
        scrambled_pages=scrambled_pages,
        ocr_pages=ocr_pages,
        visual_pages=visual_pages,
    )
    if not evidence_check.passed:
        raise EvidenceFailure(evidence_check)

    # Materiality gate for forecast-delta evidence: an immaterial move is not a
    # view. Below the floor is a hard failure (reviewable, reversible).
    if candidate.basis == "forecast_delta":
        floor, magnitude = _materiality_floor_and_magnitude(candidate)
        if magnitude < floor:
            raise MaterialityFailure(
                f"forecast delta {_fmt(magnitude)}{candidate.delta_unit} is below the "
                f"{_fmt(floor)}{candidate.delta_unit} materiality floor "
                "(provisional, pending client confirmation)"
            )

    if checker_enabled and verdict is not None:
        failed = verdict.failed_questions()
        if failed:
            reason_code = CHECKER_FAIL_REASONS[failed[0]]
            message = verdict.note or reason_code
            if evidence_check.visual_unverified_by_text:
                message = (
                    "checker visual review failed after snapshot text could not verify "
                    f"the table/visual evidence: {message}"
                )
            raise CheckerFailure(reason_code, message)

    effective_call, call_language_note = effective_call_language(candidate)

    score = 0
    score += CALL_LANGUAGE_POINTS[effective_call]
    score += 25
    score += {"exact": 20, "semantic": 10}[candidate.taxonomy_match]
    score += 5 if candidate.conflict else 15
    score += 10 if snapshot_read_quality(snapshot_text, page_count=page_count) else 0

    checker_status = "off"
    checker_strength = ""
    checker_note = ""
    thin_cap_required = False
    if checker_enabled:
        if verdict is None:
            checker_status = "missing"
            checker_note = "no checker verdict for this candidate"
        elif verdict.all_pass:
            checker_status = "confirmed"
            checker_strength = verdict.evidence_strength or "decisive"
            if not verdict.evidence_strength:
                checker_note = (
                    "checker verdict missing evidence_strength; legacy all-pass "
                    "treated as decisive"
                )
            if checker_strength == "adequate":
                score -= CHECKER_ADEQUATE_DEDUCTION
            elif checker_strength == "thin":
                thin_cap_required = True
                checker_note = (
                    "checker evidence_strength is thin; confidence capped below High"
                )
        else:
            checker_status = "unclear"
            checker_strength = verdict.evidence_strength
            checker_note = verdict.note

    # The verbatim guarantee was weakened to key-token overlap: cap below High.
    if evidence_check.degraded:
        score = min(score, DEGRADED_PROSE_CAP)

    if evidence_check.visual_unverified_by_text and not (
        checker_enabled and verdict is not None and verdict.all_pass
    ):
        score = min(score, CHECKER_UNCONFIRMED_CAP)

    # Basis-driven caps: a forecast delta at/above the floor is still only a
    # provisional view, and an analyst inference is segregated one band below
    # stated calls. Both are held below High and forced to review.
    cap_reason = ""
    if candidate.basis == "forecast_delta":
        score = min(score, FORECAST_DELTA_CAP)
        cap_reason = (
            "Basis: forecast_delta - a house forecast endpoint "
            f"({_fmt(abs(candidate.delta_value or 0.0))}{candidate.delta_unit} move) is treated as a "
            "provisional view (delta-as-view pending client confirmation); "
            "confidence capped below High."
        )
    elif candidate.basis == "inferred":
        score = min(score, INFERRED_CAP)
        cap_reason = (
            "Basis: inferred - single-step analyst inference from macro/thematic "
            "prose; segregated one band below stated calls."
        )

    if checker_enabled:
        if checker_status != "confirmed":
            score = min(score, CHECKER_UNCONFIRMED_CAP)
    if thin_cap_required:
        score = min(score, CHECKER_THIN_CAP)
        cap_reason = _append_reason(
            cap_reason,
            "Checker: evidence_strength thin - quoted evidence supports the view "
            "only just; confidence capped below High.",
        )

    band = score_band(score)
    checker_unclear_fields = tuple(
        field for field in CHECKER_FAIL_REASONS
        if checker_enabled and verdict is not None and getattr(verdict, field) == "unclear"
    )
    review_flag = review_flag_for(
        score, candidate, checker_status=checker_status, checker_unclear_fields=checker_unclear_fields,
    )
    from marketsrecon.results import call_id
    return ConfidenceResult(
        candidate=candidate,
        confidence=score,
        band=band,
        review_flag=review_flag,
        evidence_check=evidence_check,
        checker_status=checker_status,
        checker_strength=checker_strength,
        checker_note=checker_note,
        cap_reason=cap_reason,
        call_language_note=call_language_note,
        call_language=effective_call,
        checker_unclear_fields=checker_unclear_fields,
        call_id=call_id(candidate.candidate_id) if candidate.candidate_id else None,
    )


def effective_call_language(candidate: CandidateCall) -> tuple[str, str]:
    """The call-language bucket actually scored, plus an optional note.

    `explicit_dial` reads a dial/grid position, so it is accepted only for
    table/visual evidence; on prose it downgrades to `explicit_stance` with a
    recorded note. Every other bucket passes through unchanged. Shared by
    score_candidate and the failure path so both persist the same effective
    value.
    """
    if candidate.call_language == "explicit_dial" and candidate.evidence_kind == "prose":
        return "explicit_stance", (
            "Call language: explicit_dial is accepted only for table/visual evidence; "
            "prose evidence scored as explicit_stance."
        )
    return candidate.call_language, ""


def _append_reason(existing: str, addition: str) -> str:
    return f"{existing} {addition}" if existing else addition


def _materiality_floor_and_magnitude(candidate: CandidateCall) -> tuple[float, float]:
    """Return the (floor, magnitude) pair for a forecast_delta candidate. The
    magnitude is taken as an absolute value so the gate is sign-agnostic (a move
    of a given size is material regardless of direction)."""
    floor = MATERIALITY_FLOOR_BP if candidate.delta_unit == "bp" else MATERIALITY_FLOOR_PCT
    magnitude = abs(candidate.delta_value) if candidate.delta_value is not None else 0.0
    return float(floor), magnitude


def _fmt(value: float) -> str:
    """Format a delta/floor without a trailing ``.0`` for whole numbers."""
    return f"{value:g}"


def score_band(score: int) -> str:
    if score >= 75:
        return "High"
    if score >= 50:
        return "Medium"
    return "Low"


def review_flag_for(
    score: int,
    candidate: CandidateCall,
    *,
    checker_status: str = "off",
    checker_unclear_fields: tuple[str, ...] = (),
) -> str:
    """Derive the flag from validation facts before assembly or reconciliation."""
    from marketsrecon.results import derive_call_review_status

    return derive_call_review_status(
        confidence=score, conflict=candidate.conflict, view=candidate.view,
        checker_status=checker_status, checker_unclear_fields=checker_unclear_fields,
    )


def _prose_evidence_passes(candidate: CandidateCall, snapshot_text: str) -> EvidenceCheck:
    """Every span must match the snapshot in order through deterministic tiers.

    Tier 1 is raw exact substring matching. Tier 2a is symmetric deterministic
    normalization. Tier 2b is an ordered token subsequence with bounded injected
    noise between quote tokens and a bounded total window. Paragraph chunks
    use exact and token-preserving normalized matches. A single span keeps
    the original contiguous-quote contract through tiers 1-2a; multiple spans
    still obey the join guardrails so a paraphrase or reversed stitch cannot
    slip by.
    """
    raw_spans = [span.strip() for span in candidate.evidence_spans if span.strip()]
    spans = [
        normalized for span in raw_spans
        if (normalized := normalize_quote_text(span, preserve_tokens=candidate.paragraph_chunk))
    ]
    if not spans:
        return EvidenceCheck(False, HARD_FAILURE_QUOTE, "prose quote is empty")
    if len(spans) > MAX_PROSE_SPANS:
        return EvidenceCheck(
            False, HARD_FAILURE_QUOTE, f"prose quote has more than {MAX_PROSE_SPANS} spans"
        )
    if len(spans) > 1:
        for span in candidate.evidence_spans:
            if len(_meaningful_tokens(span)) < MIN_SPAN_MEANINGFUL_TOKENS:
                return EvidenceCheck(
                    False, HARD_FAILURE_QUOTE, "a prose quote span is too short to verify"
                )

    exact = _spans_in_order(snapshot_text, raw_spans, complete_tokens=candidate.paragraph_chunk)
    if exact == "matched":
        return EvidenceCheck(True, quote_match="exact")
    if exact == "out_of_order":
        return EvidenceCheck(
            False, HARD_FAILURE_QUOTE, "prose quote spans are out of document order"
        )

    source = normalize_quote_text(snapshot_text, preserve_tokens=candidate.paragraph_chunk)
    normalized = _spans_in_order(source, spans, complete_tokens=candidate.paragraph_chunk)
    if normalized == "matched":
        return EvidenceCheck(True, quote_match="normalized")
    if normalized == "out_of_order":
        return EvidenceCheck(
            False, HARD_FAILURE_QUOTE, "prose quote spans are out of document order"
        )

    if not candidate.paragraph_chunk and _spans_match_ordered_subsequence(source, spans):
        return EvidenceCheck(
            True,
            message=(
                "prose quote matched as ordered token subsequence "
                f"(max {SUBSEQUENCE_MAX_NOISE_TOKENS_PER_GAP} injected tokens per gap, "
                f"window <= {SUBSEQUENCE_MAX_WINDOW_MULTIPLE}x quote length); "
                "confidence capped"
            ),
            degraded=True,
            quote_match="subsequence",
        )

    where = " in the current chunk" if candidate.paragraph_chunk else ""
    return EvidenceCheck(False, HARD_FAILURE_QUOTE, f"prose quote was not found{where}")


def find_text_quote(source: str, span: str, start: int = 0, end: int | None = None) -> int:
    """Find a contiguous quote without matching part of a word or amount."""
    if not span:
        return -1
    unsigned_amount = re.match(r"[.,]?\d", span)
    if unsigned_amount or re.match(rf"[+{_DASH_VARIANTS}-][ \t]*[.,]?\d", span):
        before = rf"(?<![\w.+$€£¥{_DASH_VARIANTS}-])"
    else:
        before = r"(?<!\w)" if span[0].isalnum() else ""
    if span[-1].isdigit():
        after = r"(?!\w|[.,]\d|[ \t]*(?:[%％]|(?i:bps?)\b))"
    else:
        after = r"(?!\w)" if span[-1].isalnum() else ""
    pattern = re.compile(f"{before}{re.escape(span)}{after}")
    for match in pattern.finditer(source, start, len(source) if end is None else end):
        if unsigned_amount:
            prior = match.start() - 1
            while prior >= 0 and source[prior] in " \t\u00a0":
                prior -= 1
            if prior >= 0 and source[prior] in f"+-{_DASH_VARIANTS}":
                continue
        return match.start()
    return -1


def _spans_in_order(source: str, spans: list[str], *, complete_tokens: bool = False) -> str:
    find = find_text_quote if complete_tokens else str.find
    cursor = 0
    for span in spans:
        index = find(source, span, cursor)
        if index == -1:
            # Present but only before the cursor => the spans are stitched out of
            # document order; genuinely absent => a paraphrase or fabrication.
            if find(source, span) >= 0:
                return "out_of_order"
            return "missing"
        cursor = index + len(span)
    return "matched"


def _spans_match_ordered_subsequence(source: str, spans: list[str]) -> bool:
    source_tokens = _quote_match_tokens(source)
    cursor = 0
    for span in spans:
        quote_tokens = _quote_match_tokens(span)
        if not quote_tokens:
            return False
        match = _find_ordered_subsequence(source_tokens, quote_tokens, start=cursor)
        if match is None:
            return False
        cursor = match[1] + 1
    return True


def _find_ordered_subsequence(
    source_tokens: list[str], quote_tokens: list[str], *, start: int = 0
) -> tuple[int, int] | None:
    max_window = max(len(quote_tokens), len(quote_tokens) * SUBSEQUENCE_MAX_WINDOW_MULTIPLE)
    for start_index in range(start, len(source_tokens)):
        if source_tokens[start_index] != quote_tokens[0]:
            continue
        previous = start_index
        matched = 1
        for token in quote_tokens[1:]:
            next_index = _next_token_index(source_tokens, token, previous + 1)
            if next_index is None:
                break
            if next_index - previous - 1 > SUBSEQUENCE_MAX_NOISE_TOKENS_PER_GAP:
                break
            if next_index - start_index + 1 > max_window:
                break
            previous = next_index
            matched += 1
        if matched == len(quote_tokens):
            return start_index, previous
    return None


def _next_token_index(tokens: list[str], token: str, start: int) -> int | None:
    for index in range(start, len(tokens)):
        if tokens[index] == token:
            return index
    return None


def _quote_match_tokens(value: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", normalize_quote_text(value).lower())


def _degraded_prose_evidence_passes(
    candidate: CandidateCall,
    snapshot_text: str,
    cited_page: int,
    *,
    page_issue: str,
    message_detail: str,
) -> EvidenceCheck:
    """Prose fallback for pages whose text layer cannot preserve source order.

    Scrambled pages and OCR pages both get the same weaker key-token overlap
    check. Every returned check is marked degraded so the score is capped and
    the outcome is recorded for review.
    """
    if _key_tokens_overlap(candidate.evidence_quote, snapshot_text):
        return EvidenceCheck(
            True,
            message=(
                f"page p.{cited_page} flagged {page_issue} ({message_detail}); "
                "prose verbatim check degraded to key-token overlap "
                "(confidence capped)"
            ),
            degraded=True,
            quote_match="key_tokens",
        )
    return EvidenceCheck(
        False,
        HARD_FAILURE_QUOTE,
        f"page p.{cited_page} flagged {page_issue} ({message_detail}); "
        "prose verbatim check degraded to key-token overlap, which also failed",
        degraded=True,
    )


def _table_or_visual_evidence_passes(
    candidate: CandidateCall,
    snapshot_text: str,
    *,
    visual_pages: frozenset[int] = frozenset(),
) -> EvidenceCheck:
    if not candidate.region_specific:
        return EvidenceCheck(
            False,
            HARD_FAILURE_VISUAL_LOCATOR,
            "table/visual evidence needs page plus table, figure, grid, caption, or heading",
        )

    if candidate.paragraph_chunk:
        if artifact_quote_locations(normalize_artifact_text(snapshot_text), candidate.evidence_spans):
            return EvidenceCheck(True)
        return EvidenceCheck(
            False, HARD_FAILURE_EVIDENCE,
            "table/visual evidence tokens were not found in order in the current chunk",
        )

    if not _meaningful_tokens(candidate.evidence_quote):
        return EvidenceCheck(False, HARD_FAILURE_EVIDENCE, "table/visual evidence is empty")
    if not _key_tokens_overlap(candidate.evidence_quote, snapshot_text):
        cited_page = next(iter(candidate.cited_pages), None)
        if cited_page is not None and cited_page in visual_pages:
            return EvidenceCheck(
                True,
                VISUAL_UNVERIFIED_BY_TEXT,
                "table/visual evidence tokens were not found in snapshot text; "
                "eligible for checker visual verification because the cited page "
                "comes from a print-captured or visual-heavy source",
                visual_unverified_by_text=True,
            )
        return EvidenceCheck(
            False,
            HARD_FAILURE_EVIDENCE,
            "table/visual evidence tokens were not found in snapshot text",
        )
    return EvidenceCheck(True)


def normalize_artifact_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return re.sub(f"[{_DASH_VARIANTS}]", "-", normalized)


def _artifact_tokens(normalized: str):
    """Retain finance-bearing words, signs and glyphs while folding separators."""
    for match in _ARTIFACT_TOKEN.finditer(normalized):
        token = match[0]
        if token in ("vs", "versus", "|", "~"):
            continue
        if len(token) == 1 and not (token.isalnum() or token in "%+-" or unicodedata.category(token).startswith("S")):
            continue
        token = token.replace(" ", "").replace("\t", "")
        token = token.removesuffix("s") if token.endswith("bps") else token
        yield f"\0{token}\0", match.start(), match.end()


def artifact_quote_locations(normalized: str, spans: tuple[str, ...]) -> list[tuple[int, int]]:
    """Match formatted spans in order and return their normalized source offsets."""
    tokens = []
    starts, ends = {}, {}
    offset = 0
    for token, start, end in _artifact_tokens(normalized):
        tokens.append(token)
        starts[offset] = start
        offset += len(token)
        ends[offset] = end
    corpus = "".join(tokens)
    locations = []
    cursor = 0
    for span in spans:
        quote = "".join(token for token, _, _ in _artifact_tokens(normalize_artifact_text(span)))
        index = corpus.find(quote, cursor)
        if not quote or index < 0:
            return []
        cursor = index + len(quote)
        locations.append((starts[index], ends[cursor]))
    return locations


def _key_tokens_overlap(evidence_quote: str, snapshot_text: str) -> bool:
    """At least two (or all, if fewer) of the evidence's meaningful tokens must
    appear somewhere in the snapshot. Order is not checked - this is the weaker
    guarantee used for evidence the snapshot cannot preserve verbatim (tables,
    visuals, and scrambled-page prose)."""
    quote_tokens = set(_meaningful_tokens(evidence_quote))
    if not quote_tokens:
        return False
    source_tokens = set(_meaningful_tokens(snapshot_text))
    return len(quote_tokens & source_tokens) >= min(2, len(quote_tokens))


def _cited_page(locator: str) -> int | None:
    """First page number in a locator like ``p.2`` / ``p. 2 - Regional grid``."""
    match = re.search(r"p\.?\s*(\d+)", locator, flags=re.IGNORECASE)
    return int(match.group(1)) if match else None


def _has_specific_visual_locator(locator: str) -> bool:
    lowered = locator.lower()
    if _cited_page(locator) is None and not re.search(r"\bchar:\d+-\d+\b", lowered):
        return False
    if re.fullmatch(r"\s*p\.?\s*\d+\s*", lowered):
        return False
    if re.fullmatch(r"\s*char:\d+-\d+\s*", lowered):
        return False
    keywords = (
        "table",
        "figure",
        "fig.",
        "grid",
        "chart",
        "dashboard",
        "matrix",
        "caption",
        "heading",
        "panel",
        "view",
    )
    return (
        any(keyword in lowered for keyword in keywords)
        or " - " in lowered
        or "\u2014" in locator
        or "\u2013" in locator
    )


def _meaningful_tokens(value: str) -> list[str]:
    normalized = normalize_quote_text(value).lower()
    tokens = re.findall(r"[a-z0-9][a-z0-9-]{2,}", normalized)
    stopwords = {"the", "and", "for", "from", "with", "that", "this", "are", "was", "were"}
    return [token for token in tokens if token not in stopwords]
