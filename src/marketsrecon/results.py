"""Authoritative results contract: typed records, JSON form and strict validation.

Specification: `docs/RESULTS_CONTRACT.md`. JSON schema: `results_schema.json`,
generated from these dataclasses by `results_json_schema`.

This module defines data and checks data. Source and reconciliation producers
create its records. It must never read display wording: page
numbers, review status and evidence origin come from structured fields only, so
it does not import `commentary` or `pagecheck`. A unit test enforces that.

Fields are required unless marked optional on the wire. Validation messages
name fields and identifiers and do not echo client text.
"""

from __future__ import annotations

from collections import Counter
from collections import Counter
from collections.abc import Collection
from dataclasses import Field, dataclass, field, fields, is_dataclass
from datetime import datetime
from functools import lru_cache
import hashlib
import json
import math
import re
import types
from typing import Annotated, Any, Iterable, Literal, Union, get_args, get_origin, get_type_hints
import unicodedata

from marketsrecon.confidence import CHECKER_FAIL_REASONS, CHECKER_UNCONFIRMED_CAP, effective_call_language, score_band
from marketsrecon.normalize import leaf_key, normalize_firm
from marketsrecon.schemas import QualifierProposal
from marketsrecon.taxonomy import Taxonomy, load_taxonomy

SCHEMA_VERSION = "1.0"
ID_SCHEME = "content-sha256-v1"
UNCERTAIN_REVIEW_POLICY = "checker_doubt"


class ResultsValidationError(ValueError):
    """A results file or record breaks the contract. `.problems` lists each."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = tuple(problems)


# --------------------------------------------------------------------------- #
# Field constraints (carried in type hints, used by the decoder and the schema)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class _Pattern:
    regex: str

    def check(self, value: str, path: str) -> None:
        if not re.fullmatch(self.regex, value):
            raise ResultsValidationError([f"{path}: does not match the required format"])


@dataclass(frozen=True)
class _CalendarPattern(_Pattern):
    """A date or time in the right format that also exists on the calendar."""

    def check(self, value: str, path: str) -> None:
        _Pattern.check(self, value, path)
        try:
            datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise ResultsValidationError([f"{path}: not a real date"]) from None


@dataclass(frozen=True)
class _Range:
    minimum: int
    maximum: int | None = None

    def check(self, value: int, path: str) -> None:
        if value < self.minimum or (self.maximum is not None and value > self.maximum):
            raise ResultsValidationError([f"{path}: outside the allowed range"])


_HEX32 = "[0-9a-f]{32}"
BatchId = Annotated[str, _Pattern(f"bat_{_HEX32}")]
DocumentVersionId = Annotated[str, _Pattern(f"doc_{_HEX32}")]
CandidateId = Annotated[str, _Pattern(f"can_{_HEX32}")]
CallId = Annotated[str, _Pattern(f"cal_{_HEX32}")]
PassageId = Annotated[str, _Pattern(f"pas_{_HEX32}")]
EvidenceKey = Annotated[str, _Pattern(f"evk_{_HEX32}")]
DecisionId = Annotated[str, _Pattern(f"dec_{_HEX32}")]
ResultId = Annotated[str, _Pattern(f"res_{_HEX32}")]
ResultVersion = Annotated[str, _Pattern(f"ver_{_HEX32}")]
FailureId = Annotated[str, _Pattern(f"fai_{_HEX32}")]
ProcessingId = Annotated[str, _Pattern(f"prc_{_HEX32}")]
Sha256 = Annotated[str, _Pattern("[0-9a-f]{64}")]
# Gregorian dates, including century exceptions. datetime rejects year zero.
_DATE_YEAR = r"(?!0000)[0-9]{4}"
_LEAP_YEAR = r"(?:[0-9]{2}(?:0[48]|[2468][048]|[13579][26])|(?:0[48]|[2468][048]|[13579][26])00)"
_CALENDAR_DATE = (
    rf"(?:{_DATE_YEAR}-(?:(?:01|03|05|07|08|10|12)-(?:0[1-9]|[12][0-9]|3[01])"
    rf"|(?:04|06|09|11)-(?:0[1-9]|[12][0-9]|30)|02-(?:0[1-9]|1[0-9]|2[0-8]))|{_LEAP_YEAR}-02-29)"
)
IsoDate = Annotated[str, _CalendarPattern(_CALENDAR_DATE + r"(?![\s\S])")]
UtcTimestamp = Annotated[str, _CalendarPattern(
    _CALENDAR_DATE + r"T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]Z(?![\s\S])"
)]
Page = Annotated[int, _Range(1)]
Offset = Annotated[int, _Range(0)]
Ordinal = Annotated[int, _Range(0)]
Score = Annotated[int, _Range(0, 100)]

# Value sets shared with the pipeline stay in `schemas.py`; a unit test keeps
# these literals equal to them.
View = Literal["O", "N", "U", "UNCERTAIN"]
TaxonomyMatch = Literal["exact", "semantic", "none"]
CallLanguage = Literal["explicit_dial", "explicit_stance", "directional", "implied", "none"]
EvidenceKind = Literal["prose", "table", "visual"]
Basis = Literal["stated", "forecast_delta", "inferred"]
DeltaUnit = Literal["bp", "pct"]
CheckerAnswer = Literal["pass", "unclear"]
EvidenceStrength = Literal["decisive", "adequate", "thin"]
CheckerStatus = Literal["off", "confirmed", "unclear", "missing"]
Band = Literal["High", "Medium", "Low"]
ReviewStatus = Literal["none", "review", "strong_review"]
Severity = Literal["info", "review", "strong_review"]
ChunkKind = Literal["text_chars", "native_pdf_pages", "paired_pdf_pages"]
SourceType = Literal["md", "txt", "pdf", "html"]
DateFrom = Literal["", "md_text", "txt_text", "pdf_text", "html"]
EvidenceOrigin = Literal["markdown", "pdf"]
RowEvidenceOrigin = Literal["markdown", "pdf", "both"]
QualifierVerificationStatus = Literal["text_verified", "visual_verified", "not_verified", "not_independently_checked"]
MatchBasis = Literal["whole_page", "columns", "pdf_read", "unverified", "ambiguous", "not_found"]
PageOutcome = Literal[
    "confirmed", "corrected", "added", "ambiguous", "not_found", "pdf_read", "no_pdf", "not_checked",
]
QuoteMatch = Literal["exact", "normalized", "subsequence", "key_tokens", "visual", "none"]
ScoreCap = Literal[
    "degraded_evidence",
    "visual_unconfirmed",
    "forecast_delta",
    "inferred",
    "checker_unconfirmed",
    "checker_thin",
]
Stage = Literal[
    "ingest",
    "extraction",
    "validation",
    "page_check",
    "assembly",
    "shared_evidence",
    "exact_scope",
    "near_leaf",
]
ReasonScope = Literal["result", "passage"]
ResolutionStatus = Literal["resolved", "unresolved"]
FailureScope = Literal["candidate", "chunk", "document"]
DecisionKind = Literal[
    "assembly_same_view",
    "assembly_stated_over_implied",
    "assembly_arbiter",
    "assembly_unresolved",
    "assembly_cross_leaf",
    "assembly_shared_evidence",
    "assembly_shared_evidence_failed",
    "assembly_sibling_tripwire",
    "reconcile_exact_merge",
    "reconcile_exact_distinct",
    "reconcile_exact_precedence",
    "reconcile_exact_unresolved",
    "reconcile_exact_text_resolved",
    "reconcile_exact_text_unresolved",
    "reconcile_exact_rule_resolved",
    "reconcile_exact_rule_uncertain",
    "reconcile_near_leaf_merge",
    "reconcile_near_leaf_supersede",
    "reconcile_near_leaf_distinct",
    "reconcile_near_leaf_needs_human",
]
MemberRole = Literal[
    "winner",
    "merged",
    "superseded",
    "challenger",
    "arbitrated_out",
    "kept",
    "kept_unresolved",
    "dropped",
    "dropped_unresolved",
]
PrecedenceRule = Literal[
    "", "same_view_merge", "recency", "basis", "confidence", "needs_human", "verbatim_evidence",
    "majority_view", "two_row_conflict", "majority_tie",
    "recency_majority_view", "recency_two_row_conflict", "recency_majority_tie",
]
ModelVerdict = Literal["", "same_claim", "distinct_claims", "distinct", "needs_human", "O", "N", "U", "cannot_tell"]

# The retired model judgment of conflicting views. Historical: kept so published
# results that used it still validate; current reconciliation never produces them.
TEXT_DECISION_KINDS = frozenset({"reconcile_exact_text_resolved", "reconcile_exact_text_unresolved"})
# The client's conflict rule, applied in code with no model. A
# `recency` rule, alone or as a prefix, means the strictly newest document's
# rows were kept and older rows were superseded.
RULE_DECISION_KINDS = frozenset({"reconcile_exact_rule_resolved", "reconcile_exact_rule_uncertain"})
_RESOLVED_RULES = frozenset({"recency", "majority_view", "recency_majority_view"})
_UNCERTAIN_RULES = frozenset({"two_row_conflict", "majority_tie", "recency_two_row_conflict", "recency_majority_tie"})
# Decisions that settle a conflicting view on one leaf and keep the retained
# rows' evidence together in one result.
VIEW_DECISION_KINDS = TEXT_DECISION_KINDS | RULE_DECISION_KINDS

# Decisions that leave a judgment open. Any result holding one of their calls is
# unresolved, whichever later step touched that call.
UNRESOLVED_DECISION_KINDS = frozenset(
    {
        "reconcile_exact_unresolved",
        "reconcile_exact_text_unresolved",
        "reconcile_exact_rule_uncertain",
        "reconcile_near_leaf_needs_human",
        "assembly_shared_evidence_failed",
    }
)
# Decisions whose members all end up in one result.
MERGE_DECISION_KINDS = frozenset(
    {
        "assembly_same_view",
        "assembly_stated_over_implied",
        "assembly_arbiter",
        "reconcile_exact_merge",
        "reconcile_exact_precedence",
        "reconcile_near_leaf_merge",
        "reconcile_near_leaf_supersede",
    }
) | VIEW_DECISION_KINDS
# Roles whose passages stay in the surviving result, by decision kind. A near-leaf
# supersede keeps the other view's wording in the row, so a result may hold a
# passage whose own call took a different view. An exact-pass supersede does not.
_RETAINED_ROLES = frozenset({"winner", "merged"})
_NEAR_LEAF_RETAINED_ROLES = frozenset({"winner", "merged", "superseded"})
_ROLES_BY_KIND: dict[str, frozenset[str]] = {
    "assembly_same_view": frozenset({"winner", "merged"}),
    "assembly_stated_over_implied": frozenset({"winner", "merged", "challenger"}),
    "assembly_arbiter": frozenset({"winner", "arbitrated_out"}),
    "assembly_unresolved": frozenset({"dropped_unresolved"}),
    "assembly_cross_leaf": frozenset({"kept", "dropped"}),
    "assembly_shared_evidence": frozenset({"kept", "dropped"}),
    "assembly_shared_evidence_failed": frozenset({"kept_unresolved"}),
    "assembly_sibling_tripwire": frozenset({"kept"}),
    "reconcile_exact_merge": frozenset({"winner", "merged"}),
    "reconcile_exact_distinct": frozenset({"kept"}),
    "reconcile_exact_precedence": frozenset({"winner", "superseded"}),
    "reconcile_exact_unresolved": frozenset({"kept_unresolved"}),
    **dict.fromkeys(TEXT_DECISION_KINDS, _RETAINED_ROLES),
    **dict.fromkeys(RULE_DECISION_KINDS, _RETAINED_ROLES | {"superseded"}),
    "reconcile_near_leaf_merge": frozenset({"winner", "merged"}),
    "reconcile_near_leaf_supersede": frozenset({"winner", "superseded"}),
    "reconcile_near_leaf_distinct": frozenset({"kept"}),
    "reconcile_near_leaf_needs_human": frozenset({"kept_unresolved"}),
}
_ONE_WINNER_KINDS = frozenset(
    kind for kind, roles in _ROLES_BY_KIND.items() if "winner" in roles
)
_SHARED_EVIDENCE_KINDS = frozenset({"assembly_shared_evidence", "assembly_shared_evidence_failed"})
# Roles whose calls cannot contribute to any result. An exact-pass `superseded` loses
# its passage too; a near-leaf `superseded` keeps it.
_LOSING_ROLES = frozenset({"dropped", "dropped_unresolved", "arbitrated_out", "challenger"})
_RULES_BY_KIND: dict[str, frozenset[str]] = {
    "reconcile_exact_merge": frozenset({"same_view_merge"}),
    "reconcile_exact_precedence": frozenset({"recency", "basis", "confidence"}),
    "reconcile_exact_unresolved": frozenset({"needs_human", ""}),
    **dict.fromkeys(TEXT_DECISION_KINDS, frozenset({"verbatim_evidence"})),
    "reconcile_exact_rule_resolved": _RESOLVED_RULES,
    "reconcile_exact_rule_uncertain": _UNCERTAIN_RULES,
}
_VERDICTS_BY_KIND: dict[str, frozenset[str]] = {
    "reconcile_exact_merge": frozenset({"", "same_claim", "distinct_claims"}),
    "reconcile_exact_distinct": frozenset({"distinct_claims"}),
    "reconcile_exact_precedence": frozenset({"same_claim", "distinct_claims"}),
    "reconcile_exact_unresolved": frozenset({"same_claim", "distinct_claims", "needs_human"}),
    "reconcile_exact_text_resolved": frozenset({"O", "N", "U"}),
    "reconcile_exact_text_unresolved": frozenset({"cannot_tell"}),
    "reconcile_near_leaf_merge": frozenset({"same_claim"}),
    "reconcile_near_leaf_supersede": frozenset({"same_claim"}),
    "reconcile_near_leaf_distinct": frozenset({"same_claim", "distinct"}),
    "reconcile_near_leaf_needs_human": frozenset({"needs_human"}),
}
_STAGE_ORDER = {"assembly": 0, "shared_evidence": 0, "exact_scope": 1, "near_leaf": 2}
# The reason a decision in a result's lineage must have left on it.
_REASONS_BY_KIND: dict[str, frozenset[str]] = {
    "assembly_stated_over_implied": frozenset({"implied_challenge"}),
    "assembly_arbiter": frozenset({"arbiter_resolved"}),
    "assembly_shared_evidence": frozenset({"shared_evidence_kept_separate", "shared_evidence_most_compelling"}),
    "assembly_shared_evidence_failed": frozenset({"shared_evidence_unranked"}),
    "assembly_sibling_tripwire": frozenset({"sibling_opposite_views"}),
    "reconcile_exact_precedence": frozenset({"precedence_resolved"}),
    "reconcile_exact_text_resolved": frozenset({"text_conflict_resolved"}),
    "reconcile_exact_text_unresolved": frozenset({"text_conflict_unresolved"}),
    "reconcile_exact_rule_resolved": frozenset({"conflict_rule_resolved"}),
    "reconcile_exact_rule_uncertain": frozenset({"conflict_rule_uncertain"}),
    "reconcile_near_leaf_merge": frozenset({"near_leaf_merged"}),
    "reconcile_near_leaf_supersede": frozenset({"near_leaf_superseded"}),
    "reconcile_near_leaf_needs_human": frozenset({"near_leaf_needs_human"}),
}
_UNRESOLVED_EXACT_REASON = {
    "needs_human": "scope_needs_human",
    "same_claim": "conflict_unresolved",
    "distinct_claims": "distinct_unresolved",
}


def _decision_stage(kind: str) -> str:
    if kind in _SHARED_EVIDENCE_KINDS:
        return "shared_evidence"
    if kind.startswith("reconcile_exact"):
        return "exact_scope"
    if kind.startswith("reconcile_near_leaf"):
        return "near_leaf"
    return "assembly"


# --------------------------------------------------------------------------- #
# Review reason registry
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class ReasonCode:
    """One registered review reason. `severity` decides the review status:
    `info` never raises it. `decision_kinds` lists the decision a reason instance
    must name; empty means it names none. `display` is today's wording, recorded
    so producers can keep notes identical; no logic may read it back."""

    code: str
    severity: str
    stage: str
    trigger: str
    display: str
    decision_kinds: tuple[str, ...] = ()


def _reason(code, severity, stage, trigger, display, *decision_kinds) -> ReasonCode:
    return ReasonCode(code, severity, stage, trigger, display, decision_kinds)


REVIEW_REASONS: dict[str, ReasonCode] = {
    entry.code: entry
    for entry in (
        # Checker status and confidence.review_flag_for. On a retained (non-primary)
        # passage the same codes apply at scope "passage"; there the note reads
        # `Retained evidence from "<title>" (chunk ...; locator ...; quote "..."): ...`.
        _reason("low_confidence", "strong_review", "validation", "confidence below 50",
                "No note on a primary passage; retained: `Low confidence (<n>); review required.`"),
        _reason("within_source_conflict", "review", "validation", "the candidate's `conflict` is true",
                "No note on a primary passage; retained: `Within-source conflict; review required.`"),
        _reason("uncertain_view", "info", "validation", "the view is UNCERTAIN",
                "No note on a primary passage. Retained: `Uncertain view.`"),
        _reason("checker_unclear", "review", "validation",
                "direction or asset scope is unclear on UNCERTAIN. Any unclear answer flags other views.",
                "`Checker: unconfirmed (<note>).`; retained also `Unclear checker fields: <field>=unclear.`"),
        _reason("checker_missing", "review", "validation",
                "checker enabled but no verdict for this candidate, including a failed checker call",
                "`Checker: not run.`"),
        # Information only: the confidence band carries these. They never flag.
        _reason("checker_thin", "info", "validation", "all checker answers pass, evidence strength thin",
                "`Checker: checker evidence_strength is thin; confidence capped below High.` and `Checker: evidence_strength thin - ...`"),
        _reason("checker_strength_missing", "info", "validation", "all checker answers pass, no evidence strength returned",
                "`Checker: checker verdict missing evidence_strength; legacy all-pass treated as decisive.`"),
        _reason("basis_inferred", "info", "validation", "basis is inferred; score capped at 74",
                "`Basis: inferred - single-step analyst inference ...`"),
        _reason("basis_forecast_delta", "info", "validation", "basis is forecast_delta; score capped at 74",
                "`Basis: forecast_delta - a house forecast endpoint ...`"),
        _reason("evidence_degraded", "info", "validation",
                "the evidence check relaxed its verbatim guarantee (scrambled or OCR page, subsequence or visual tier)",
                "`Evidence check: <message>.`"),
        _reason("visual_unverified_by_text", "info", "validation",
                "table or visual tokens absent from the snapshot on an eligible page",
                "`Evidence check: snapshot text did not contain the table/visual tokens; checker verified the cited page image instead.`"),
        _reason("call_language_downgraded", "info", "validation", "explicit_dial on prose evidence scored as explicit_stance",
                "`Call language: explicit_dial is accepted only for table/visual evidence; ...`"),
        # Assembly judgments.
        _reason("arbiter_resolved", "review", "assembly", "the arbiter named a winner among conflicting views",
                "`Arbiter: <reasoning>`", "assembly_arbiter"),
        _reason("implied_challenge", "review", "assembly", "an inferred call disagrees with the kept stated call",
                "`Implied-call challenge (recommendation only; stated call kept): ... Review recommended.`",
                "assembly_stated_over_implied"),
        _reason("sibling_opposite_views", "review", "assembly",
                "same source, page and evidence gave O and U on leaves of one asset class",
                "`Sibling consistency: same source/page/evidence produced opposite O/U views ...; review required.`",
                "assembly_sibling_tripwire"),
        _reason("qualifier_attachment_ambiguous", "review", "assembly",
                "a qualifier-only proposal matched more than one stance in its source",
                "`Qualifier attachment: more than one stance matches this qualifier; review required.`"),
        _reason("shared_evidence_unranked", "review", "shared_evidence",
                "the shared-evidence verdict failed or was invalid, so every call was kept",
                "`Shared evidence: this passage also supports ...; the calls could not be ranked (...); all kept for review.`",
                "assembly_shared_evidence_failed"),
        _reason("shared_evidence_kept_separate", "info", "shared_evidence",
                "a valid verdict kept this call and another on one passage",
                "`Shared evidence: this passage equally supports ... (kept as separate calls).`",
                "assembly_shared_evidence"),
        _reason("shared_evidence_most_compelling", "info", "shared_evidence",
                "a valid verdict kept this call and dropped another on the same passage",
                "`Shared evidence: the same passage was also read as ...; this call was judged the most compelling fit (...).`",
                "assembly_shared_evidence"),
        # Exact-leaf reconciliation.
        _reason("scope_needs_human", "review", "exact_scope",
                "the scope gate failed or returned no verdict, so every row was kept",
                "`Also held by this firm: ... on the same asset; could not be reconciled automatically; a human should decide.`",
                "reconcile_exact_unresolved"),
        _reason("conflict_unresolved", "review", "exact_scope",
                "same claim, conflicting views, and the precedence ladder found no unique winner",
                "`Also held by this firm: ... on the same asset; could not be reconciled automatically; a human should decide.`",
                "reconcile_exact_unresolved"),
        _reason("distinct_unresolved", "review", "exact_scope",
                "distinct claims, conflicting views, and the precedence ladder found no unique winner",
                "`Also held by this firm: ... on the same asset; read as distinct claims (...) and no rule picks one; a human should decide.`",
                "reconcile_exact_unresolved"),
        _reason("precedence_resolved", "review", "exact_scope",
                "conflicting views resolved by recency, basis or confidence",
                "`Also held by this firm: ... on the same asset...; this row kept by <rule> (<detail>), the other view is listed in the failures file.`",
                "reconcile_exact_precedence"),
        _reason("distinct_same_view_merged", "info", "exact_scope",
                "distinct claims with one view, merged to keep one row per firm and asset",
                "`Also held by this firm: the same view in ... (read as distinct claims: ...); merged to keep one row per asset.`",
                "reconcile_exact_merge"),
        # Historical: the retired model judgment of conflicting views.
        _reason("text_conflict_resolved", "review", "exact_scope",
                "verbatim evidence settled the conflicting views on one leaf",
                "`Conflicting views resolved to <view> using the verbatim evidence. Review recommended.`",
                "reconcile_exact_text_resolved"),
        _reason("text_conflict_unresolved", "review", "exact_scope",
                "the text judgment did not establish one definite view",
                "`The verbatim evidence did not settle the conflicting views. Review required.`",
                "reconcile_exact_text_unresolved"),
        # The client's conflict rule.
        _reason("conflict_rule_resolved", "review", "exact_scope",
                "conflicting views settled by the newest document or the most common view",
                "`Conflicting views (<counts>). Kept the most common view, <view>, with every row's evidence. "
                "Review recommended.`; after recency the note first names the newest document and the older rows.",
                "reconcile_exact_rule_resolved"),
        _reason("conflict_rule_uncertain", "review", "exact_scope",
                "two conflicting rows, or a tie for the most common view, gave UNCERTAIN",
                "`Two rows hold conflicting views (<counts>). Marked UNCERTAIN with both rows' evidence. Review "
                "required.` or `Conflicting views tie for most common (<counts>). Marked UNCERTAIN ...`",
                "reconcile_exact_rule_uncertain"),
        # Near-leaf reconciliation.
        _reason("near_leaf_merged", "review", "near_leaf", "same-view rows on related leaves read as one call",
                "`Merged from related assets: ... (read as one call on '<leaf>'; review recommended).`",
                "reconcile_near_leaf_merge"),
        _reason("near_leaf_superseded", "review", "near_leaf", "conflicting-view rows on related leaves read as one call",
                "`Merged from related assets: ... (read as one call on '<leaf>'; review recommended).`",
                "reconcile_near_leaf_supersede"),
        _reason("near_leaf_needs_human", "review", "near_leaf",
                "the near-leaf judge failed or its verdict was invalid, so every row was kept",
                "No note: only the review flag is set.", "reconcile_near_leaf_needs_human"),
        # Page check. Information only, as now.
        _reason("page_corrected", "info", "page_check", "the quote is on one PDF page other than the cited one",
                "`Page check: p.<cited> corrected to p.<found> (quote found on that page of the PDF...).`"),
        _reason("page_added", "info", "page_check", "the quote is on one PDF page and none was cited",
                "`Page check: p.<found> added (quote found on that page of the PDF...).`"),
        _reason("page_removed_ambiguous", "info", "page_check", "a cited quote is on several PDF pages",
                "`Page check: page removed: the quote appears on <pages> of the PDF.`"),
        _reason("page_not_verified", "info", "page_check", "a cited quote did not match the PDF text and its page was kept",
                "`Page check: p.<cited> not text-verified (quote not found word for word in the PDF text).`"),
        _reason("page_removed_not_found", "info", "page_check", "a cited quote was on no PDF page and its page was removed (legacy)",
                "`Page check: page removed: the quote was not found word for word in the PDF text ...`"),
    )
}

# Reasons that mean the machine left the judgment open.
UNRESOLVED_REASON_CODES = frozenset(
    {
        "scope_needs_human",
        "conflict_unresolved",
        "distinct_unresolved",
        "text_conflict_unresolved",
        "conflict_rule_uncertain",
        "near_leaf_needs_human",
        "shared_evidence_unranked",
    }
)

# Every failure reason code that can reach a failures file. A unit test keeps this
# equal to `assemble.ALL_REASON_CODES`.
FAILURE_REASON_CODES = frozenset(
    {
        "taxonomy_no_match",
        "quote_not_found",
        "quote_not_found_visual",
        "qualifier_quote_not_found",
        "qualifier_unattached",
        "visual_locator_missing",
        "evidence_check_failed",
        "delta_below_materiality",
        "checker_sign_mismatch",
        "checker_not_forward_looking",
        "checker_asset_mismatch",
        "arbitrated_out",
        "unresolved_conflict",
        "duplicate_same_view",
        "duplicate_cross_leaf",
        "implied_challenges_stated",
        "source_metadata_missing",
        "shared_evidence_weaker_fit",
        "json_parse_error",
        "engine_error",
        "checker_error",
        "ingest_error",
        "merged_by_reconcile",
        "superseded_by_reconcile",
        "conflicting_views_consolidated",
        "near_leaf_merged",
        "near_leaf_superseded",
    }
)
# The stage that emits each failure code.
FAILURE_STAGES: dict[str, str] = {
    **{code: "validation" for code in (
        "taxonomy_no_match", "quote_not_found", "quote_not_found_visual", "visual_locator_missing",
        "evidence_check_failed", "delta_below_materiality", "checker_sign_mismatch",
        "checker_not_forward_looking", "checker_asset_mismatch", "checker_error", "qualifier_quote_not_found",
    )},
    **{code: "assembly" for code in (
        "arbitrated_out", "unresolved_conflict", "duplicate_same_view", "duplicate_cross_leaf",
        "implied_challenges_stated", "source_metadata_missing", "qualifier_unattached",
    )},
    "shared_evidence_weaker_fit": "shared_evidence",
    "json_parse_error": "extraction",
    "engine_error": "extraction",
    "ingest_error": "ingest",
    "merged_by_reconcile": "exact_scope",
    "superseded_by_reconcile": "exact_scope",
    "conflicting_views_consolidated": "exact_scope",
    "near_leaf_merged": "near_leaf",
    "near_leaf_superseded": "near_leaf",
}
_CHUNK_FAILURES = frozenset({"json_parse_error", "engine_error", "qualifier_quote_not_found", "qualifier_unattached"})
_DOCUMENT_FAILURES = frozenset({"ingest_error", "checker_error"})
# Hard validation failures happen before a validated call exists.
_NO_CALL_FAILURES = frozenset(
    {
        "taxonomy_no_match",
        "quote_not_found",
        "quote_not_found_visual",
        "visual_locator_missing",
        "evidence_check_failed",
        "delta_below_materiality",
        "checker_sign_mismatch",
        "checker_not_forward_looking",
        "checker_asset_mismatch",
    }
)
_RECONCILE_FAILURES = frozenset(
    {"merged_by_reconcile", "superseded_by_reconcile", "conflicting_views_consolidated",
     "near_leaf_merged", "near_leaf_superseded"}
)
_RETAINING_FAILURES = _RECONCILE_FAILURES - {"superseded_by_reconcile"}


# --------------------------------------------------------------------------- #
# Records
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class ModelSetting:
    stage: str
    engine: str
    model: str | None
    effort: str | None


@dataclass(frozen=True, slots=True)
class ProcessingRef:
    """Exactly what produced part of a batch. No machine paths."""

    processing_id: ProcessingId
    stage: Stage
    code_commit: str
    working_tree_clean: bool | None
    implementation_sha256: Sha256
    taxonomy_sha256: Sha256
    prompt_sha256: dict[str, Sha256]
    model_settings: tuple[ModelSetting, ...]
    text_layout: Literal["fixed_width", "paragraph", "whole_document"] | None = field(
        default=None, metadata={"omit_if_none": True}
    )


@dataclass(frozen=True, slots=True)
class Batch:
    batch_id: BatchId
    label: str
    generated_at: UtcTimestamp


@dataclass(frozen=True, slots=True)
class DocumentVersion:
    """One exact source version. The hashes bind a cited page to its source."""

    document_version_id: DocumentVersionId
    source_id: str
    firm: str
    firm_key: str
    title: str
    url: str
    source_type: SourceType
    date_text: str
    date_iso: IsoDate | None
    date_from: DateFrom
    group_id: str | None
    source_sha256: Sha256
    pdf_sha256: Sha256 | None
    pdf_page_count: Annotated[int, _Range(0)] | None
    flagged_pages: tuple[Page, ...]
    scrambled_pages: tuple[Page, ...]
    ocr_pages: tuple[Page, ...]


@dataclass(frozen=True, slots=True)
class ChunkRef:
    """The chunk a candidate was read from, so no one parses `chunk_id`."""

    chunk_id: str
    kind: ChunkKind
    pages: tuple[Page, ...]
    char_start: Offset | None
    char_end: Offset | None


@dataclass(frozen=True, slots=True)
class ModelRecordRef:
    """A pointer to a recorded model attempt. Run-scoped, so it is left out of
    every identifier, version and content hash."""

    call_id: str
    attempt: Annotated[int, _Range(1)]


@dataclass(frozen=True, slots=True)
class Candidate:
    """One model-proposed call before validation. `locator_text` is the model's
    wording. `cited_pages`, `region_label` and `region_specific` are read from it
    once, at intake; nothing downstream reads `locator_text` again."""

    candidate_id: CandidateId
    document_version_id: DocumentVersionId
    chunk: ChunkRef
    occurrence: Ordinal
    sub_asset_raw: str
    sub_asset_class: str
    taxonomy_match: TaxonomyMatch
    view: View
    call_language: CallLanguage
    evidence_kind: EvidenceKind
    evidence_spans: tuple[str, ...]
    locator_text: str
    cited_pages: tuple[Page, ...]
    region_label: str
    region_specific: bool
    reasoning: str
    conflict: bool
    basis: Basis
    delta_value: float | None
    delta_unit: DeltaUnit | None
    processing_id: ProcessingId
    model_record: ModelRecordRef | None
    visual_verifier_record: ModelRecordRef | None
    scope: str | None = field(default=None, metadata={"omit_if_none": True})
    horizon: str | None = field(default=None, metadata={"omit_if_none": True})
    qualifiers: tuple[QualifierProposal, ...] = field(default=(), metadata={"omit_if_empty": True})


@dataclass(frozen=True, slots=True)
class ValidatedCall:
    """A candidate that passed deterministic validation, with its own score."""

    call_id: CallId
    candidate_id: CandidateId
    passage_id: PassageId
    confidence: Score
    band: Band
    review_status: ReviewStatus
    effective_call_language: CallLanguage
    read_quality_ok: bool
    evidence_degraded: bool
    visual_unverified_by_text: bool
    score_caps: tuple[ScoreCap, ...]
    processing_id: ProcessingId
    # A missing marker preserves the policy on historical calls and sidecars.
    review_policy: Literal["checker_doubt"] | None = field(default=None, metadata={"omit_if_none": True})


@dataclass(frozen=True, slots=True)
class CharSpan:
    """Offsets into the raw snapshot text of the passage's origin. Set only when
    exact offsets were established; a normalized match has no raw offsets."""

    start: Offset
    end: Offset


@dataclass(frozen=True, slots=True)
class ValidatedQualifier:
    """Proposed limit with its own source location and verification status."""

    kind: str
    quote: str
    document_version_id: DocumentVersionId
    chunk: ChunkRef
    evidence_origin: EvidenceOrigin
    sub_asset_class: str
    view: View
    physical_page: Page | None = field(default=None, metadata={"omit_if_none": True})
    char_span: CharSpan | None = field(default=None, metadata={"omit_if_none": True})
    target_candidate_id: CandidateId | None = field(default=None, metadata={"omit_if_none": True})
    verification_status: QualifierVerificationStatus | None = field(default=None, metadata={"omit_if_none": True})
    attachment_status: Literal["not_independently_checked"] | None = field(
        default=None, metadata={"omit_if_none": True},
    )
    candidate_cited_pages: tuple[Page, ...] = field(default=(), metadata={"omit_if_empty": True})


@dataclass(frozen=True, slots=True)
class Locator:
    """Where a passage is. Logic reads `pages`, `cited_pages`, `found_pages` and
    `char_span`. The display strings are for people and for reproducing today's
    columns; they are never parsed.

    `pages` are 1-indexed physical PDF pages when the match basis is `whole_page`,
    `columns` or `pdf_read`. Otherwise they repeat the model's unverified claim
    (`unverified`) or are empty. `cited_pages` are as the model stated them, printed
    or physical unknown."""

    cited_pages: tuple[Page, ...]
    pages: tuple[Page, ...]
    found_pages: tuple[Page, ...]
    region_label: str
    char_span: CharSpan | None
    display_before_check: str
    display: str


@dataclass(frozen=True, slots=True)
class CheckerFields:
    """The second reader's categorical answers on this passage's call. `fail` cannot
    appear: a failed answer is a hard failure and yields no validated call."""

    status: CheckerStatus
    supports_view: CheckerAnswer | None
    forward_looking: CheckerAnswer | None
    asset_match: CheckerAnswer | None
    evidence_strength: EvidenceStrength | None
    note: str
    model_record: ModelRecordRef | None

    @property
    def unclear_fields(self) -> tuple[str, ...]:
        return tuple(name for name in CHECKER_FAIL_REASONS if getattr(self, name) == "unclear")


@dataclass(frozen=True, slots=True)
class Passage:
    """One supporting passage. It belongs to exactly one validated call; two calls
    citing the same text have two passages sharing an `evidence_key`."""

    passage_id: PassageId
    call_id: CallId
    document_version_id: DocumentVersionId
    source_title: str
    evidence_key: EvidenceKey
    evidence_kind: EvidenceKind
    spans: tuple[str, ...]
    reasoning: str
    locator: Locator
    match_basis: MatchBasis
    page_outcome: PageOutcome
    evidence_origin: EvidenceOrigin
    quote_match: QuoteMatch
    checker: CheckerFields


@dataclass(frozen=True, slots=True)
class DecisionMember:
    """One input row to a decision: the calls it held, its role and the values the
    audit files report for it. The `*_display` fields are display-only: a firm's
    spelling in an audit can differ from its document's."""

    role: MemberRole
    primary_call_id: CallId
    call_ids: tuple[CallId, ...]
    sub_asset_class: str
    view: View
    confidence: Score
    band: Band
    basis: Basis
    firm_display: str
    source_display: str
    date_display: str


@dataclass(frozen=True, slots=True)
class Decision:
    """A validation or reconciliation decision. `reason` is the model's wording,
    display-only. `lanes` and `token_overlap` apply to near-leaf decisions only."""

    decision_id: DecisionId
    stage: Stage
    kind: DecisionKind
    members: tuple[DecisionMember, ...]
    verdict: ModelVerdict
    rule: PrecedenceRule
    rule_detail: str
    reason: str
    canonical_leaf: str | None
    lanes: tuple[str, ...]
    token_overlap: str
    processing_id: ProcessingId
    model_record: ModelRecordRef | None


def same_view_superseded_members(
    decision: Decision, view: str, contributing_calls: Collection[CallId],
) -> tuple[DecisionMember, ...]:
    """Find same-claim losers whose winner still contributes the final view."""
    if decision.kind != "reconcile_exact_precedence" or decision.verdict != "same_claim":
        return ()
    if not any(member.role == "winner" and member.view == view and member.primary_call_id in contributing_calls
               for member in decision.members):
        return ()
    return tuple(member for member in decision.members if member.role == "superseded" and member.view == view)


@dataclass(frozen=True, slots=True)
class ReviewReason:
    """One structured reason on a result. `display_text` is display-only and may be
    empty: a reason can flag a result with no note, and one note can cover several
    reasons."""

    code: str
    severity: Severity
    stage: Stage
    scope: ReasonScope
    passage_id: PassageId | None
    decision_id: DecisionId | None
    display_text: str


@dataclass(frozen=True, slots=True)
class Resolution:
    """`unresolved_decision_ids` name the decisions that left this result open. All
    views stay representable: each open view is its own result, tied to the others
    through the decision they share."""

    status: ResolutionStatus
    unresolved_decision_ids: tuple[DecisionId, ...]


@dataclass(frozen=True, slots=True)
class Lineage:
    """`contributing_call_ids` are the calls whose passages this result keeps.
    `displaced_call_ids` lost to it and left no passage in it."""

    primary_call_id: CallId
    contributing_call_ids: tuple[CallId, ...]
    displaced_call_ids: tuple[CallId, ...]
    decision_ids: tuple[DecisionId, ...]
    processing_ids: tuple[ProcessingId, ...]


@dataclass(frozen=True, slots=True)
class DecisionRef:
    """Reserved pointer to a decision in the planned analyst overlay. It defines no
    action, because the client has not decided the action set. The machine writer
    always leaves it null, and no identifier, version or content hash covers it."""

    decisions_file: str
    decision_id: DecisionId


@dataclass(frozen=True, slots=True)
class DecisionTarget:
    """What an analyst decision points at, stored whole. All three parts are
    required. A content-derived result id can recur in another batch, so the batch says
    which run was reviewed, and the version says which content the analyst saw. This
    defines no action, because the client has not decided the action set."""

    batch_id: BatchId
    result_id: ResultId
    result_version: ResultVersion


@dataclass(frozen=True, slots=True)
class ResultDisplay:
    """Reader-facing strings that reproduce today's columns. Display-only."""

    date: str
    source: str
    url: str
    reasoning: str
    verbatim_evidence: str
    locator: str
    reviewer_notes: str
    full_commentary: str


@dataclass(frozen=True, slots=True)
class AuthoritativeResult:
    """One final machine call, the record exports, summaries and decisions read."""

    result_id: ResultId
    result_version: ResultVersion
    output_ordinal: Ordinal
    firm: str
    firm_key: str
    sub_asset_class: str
    asset_class_category: str
    canva_groupings: str
    asset_class: str
    view: View
    confidence: Score
    band: Band
    basis: Basis
    checker_strength: EvidenceStrength | None
    call_language: CallLanguage
    quote_match: QuoteMatch
    review_status: ReviewStatus
    review_reasons: tuple[ReviewReason, ...]
    resolution: Resolution
    passage_ids: tuple[PassageId, ...]
    evidence_origin: RowEvidenceOrigin
    lineage: Lineage
    decision_ref: DecisionRef | None
    display: ResultDisplay
    scope: str | None = field(default=None, metadata={"omit_if_none": True})
    horizon: str | None = field(default=None, metadata={"omit_if_none": True})
    qualifiers: tuple[ValidatedQualifier, ...] = field(default=(), metadata={"omit_if_empty": True})


@dataclass(frozen=True, slots=True)
class Failure:
    """One explicit failure row. A candidate-scope failure may keep its evidence in
    a result (`evidence_retained`). `source_display`, `message` and
    `checker_strength` reproduce today's cells and are display-only."""

    failure_id: FailureId
    reason_code: str
    stage: Stage
    scope: FailureScope
    occurrence: Ordinal
    source_ref: str
    firm: str
    source_display: str
    sub_asset_class: str
    view: View | None
    document_version_id: DocumentVersionId | None
    chunk_id: str
    candidate_id: CandidateId | None
    call_id: CallId | None
    related_result_id: ResultId | None
    evidence_retained: bool
    decision_id: DecisionId | None
    message: str
    checker_strength: EvidenceStrength | None
    qualifiers: tuple[ValidatedQualifier, ...] = field(default=(), metadata={"omit_if_empty": True})
    rejected_qualifier: QualifierProposal | None = field(default=None, metadata={"omit_if_none": True})


@dataclass(frozen=True, slots=True)
class ResultsFile:
    """The one authoritative results file of a batch. List order is part of the
    contract, because projections must reproduce today's row order: `failures` hold
    source failures in file order and then reconcile failures, `passages` hold
    page-checked passages in audit order and then the rest, and `decisions` keep
    their stage's audit order."""

    schema_version: Literal["1.0"]
    id_scheme: Literal["content-sha256-v1"]
    content_sha256: Sha256
    batch: Batch
    processing: tuple[ProcessingRef, ...]
    documents: tuple[DocumentVersion, ...]
    candidates: tuple[Candidate, ...]
    validated_calls: tuple[ValidatedCall, ...]
    passages: tuple[Passage, ...]
    decisions: tuple[Decision, ...]
    results: tuple[AuthoritativeResult, ...]
    failures: tuple[Failure, ...]
    validated_qualifiers: tuple[ValidatedQualifier, ...] = field(default=(), metadata={"omit_if_empty": True})


# --------------------------------------------------------------------------- #
# JSON serialization and the strict decoder
# --------------------------------------------------------------------------- #


def to_plain(value: Any) -> Any:
    """Dataclasses to dicts and tuples to lists, recursively."""
    if is_dataclass(value):
        record = {}
        for item in fields(value):
            entry = getattr(value, item.name)
            if item.metadata.get("omit_if_none") and entry is None:
                continue
            if item.metadata.get("omit_if_empty") and not entry:
                continue
            record[item.name] = to_plain(entry)
        return record
    if isinstance(value, tuple):
        return [to_plain(item) for item in value]
    if isinstance(value, dict):
        return {key: to_plain(item) for key, item in value.items()}
    return value


def dumps(results: ResultsFile) -> str:
    """The file form: stable key order, readable, one trailing newline."""
    return json.dumps(
        to_plain(results), indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False
    ) + "\n"


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ResultsValidationError(["JSON object has a duplicate key"])
    return dict(pairs)


def _reject_constant(_: str) -> None:
    raise ResultsValidationError(["JSON contains a non-finite number"])


def parse_results(text: str) -> ResultsFile:
    """Decode JSON text to typed records with no coercion. Checks shape only; call
    `validate_results` for the cross-record rules, or use `load_results`."""
    try:
        payload = json.loads(text, object_pairs_hook=_no_duplicate_keys, parse_constant=_reject_constant)
    except json.JSONDecodeError as exc:
        raise ResultsValidationError([f"not valid JSON at line {exc.lineno}"]) from None
    return decode(ResultsFile, payload)


def load_results(text: str, *, taxonomy: Taxonomy | None = None) -> ResultsFile:
    results = parse_results(text)
    validate_results(results, taxonomy=taxonomy)
    return results


def decode(record_type: type, payload: Any, path: str | None = None) -> Any:
    """Build one record from plain data, refusing unknown or missing fields, wrong
    types and values outside an enumeration."""
    return _decode_value(record_type, payload, path or record_type.__name__)


_HINTS: dict[type, dict[str, Any]] = {}


def _hints(record_type: type) -> dict[str, Any]:
    if record_type not in _HINTS:
        _HINTS[record_type] = get_type_hints(record_type, include_extras=True)
    return _HINTS[record_type]


def _decode_record(record_type: type, payload: Any, path: str) -> Any:
    if not isinstance(payload, dict):
        raise ResultsValidationError([f"{path}: must be an object"])
    hints = _hints(record_type)
    record_fields = fields(record_type)
    names = [item.name for item in record_fields]
    unknown = sorted(set(payload) - set(names))
    if unknown:
        raise ResultsValidationError([f"{path}: unknown field {name}" for name in unknown])
    missing = [item.name for item in record_fields if item.name not in payload and not _optional_field(item)]
    if missing:
        raise ResultsValidationError([f"{path}: missing field {name}" for name in missing])
    record = record_type(**{name: _decode_value(hints[name], payload[name], f"{path}.{name}")
                            for name in names if name in payload})
    if record_type is ProcessingRef and record.text_layout is not None and record.stage != "extraction":
        raise ResultsValidationError([f"{path}.text_layout: only extraction may specify a text layout"])
    return record


def _optional_field(item: Field[Any]) -> bool:
    return bool(item.metadata.get("omit_if_none") or item.metadata.get("omit_if_empty"))


def _decode_value(hint: Any, value: Any, path: str) -> Any:
    origin = get_origin(hint)
    if origin is Annotated:
        base, *constraints = get_args(hint)
        decoded = _decode_value(base, value, path)
        for constraint in constraints:
            constraint.check(decoded, path)
        return decoded
    if origin in (Union, types.UnionType):
        arms = [arm for arm in get_args(hint) if arm is not type(None)]
        if value is None:
            if len(arms) != len(get_args(hint)):
                return None
            raise ResultsValidationError([f"{path}: must not be null"])
        return _decode_value(arms[0], value, path)
    if origin is Literal:
        if not isinstance(value, str) or value not in get_args(hint):
            raise ResultsValidationError([f"{path}: not an allowed value"])
        return value
    if origin is tuple:
        if not isinstance(value, list):
            raise ResultsValidationError([f"{path}: must be a list"])
        item_hint = get_args(hint)[0]
        return tuple(_decode_value(item_hint, item, f"{path}[{index}]") for index, item in enumerate(value))
    if origin is dict:
        if not isinstance(value, dict):
            raise ResultsValidationError([f"{path}: must be an object"])
        _, value_hint = get_args(hint)
        return {key: _decode_value(value_hint, item, f"{path}.{key}") for key, item in value.items()}
    if is_dataclass(hint):
        return _decode_record(hint, value, path)
    if hint is str:
        if not isinstance(value, str):
            raise ResultsValidationError([f"{path}: must be a string"])
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise ResultsValidationError([f"{path}: is not valid text"]) from None
        return value
    if hint is bool:
        if not isinstance(value, bool):
            raise ResultsValidationError([f"{path}: must be a boolean"])
        return value
    if hint is int:
        if not isinstance(value, int) or isinstance(value, bool):
            raise ResultsValidationError([f"{path}: must be an integer"])
        return value
    if hint is float:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ResultsValidationError([f"{path}: must be a finite number"])
        return float(value)
    raise TypeError(f"unsupported contract type at {path}")


# --------------------------------------------------------------------------- #
# JSON schema (generated, so it cannot drift from the dataclasses)
# --------------------------------------------------------------------------- #


def results_json_schema() -> dict[str, Any]:
    """The JSON schema of `ResultsFile`, shipped as `results_schema.json`. It covers
    shape; the cross-record rules live in `validate_results`."""
    definitions: dict[str, Any] = {}

    def schema_for(hint: Any) -> dict[str, Any]:
        origin = get_origin(hint)
        if origin is Annotated:
            base, *constraints = get_args(hint)
            schema = dict(schema_for(base))
            for constraint in constraints:
                if isinstance(constraint, _Pattern):
                    schema["pattern"] = f"^{constraint.regex}$"
                else:
                    schema["minimum"] = constraint.minimum
                    if constraint.maximum is not None:
                        schema["maximum"] = constraint.maximum
            return schema
        if origin in (Union, types.UnionType):
            arms = [arm for arm in get_args(hint) if arm is not type(None)]
            return {"anyOf": [schema_for(arms[0]), {"type": "null"}]}
        if origin is Literal:
            return {"type": "string", "enum": list(get_args(hint))}
        if origin is tuple:
            return {"type": "array", "items": schema_for(get_args(hint)[0])}
        if origin is dict:
            return {"type": "object", "additionalProperties": schema_for(get_args(hint)[1])}
        if is_dataclass(hint):
            name = hint.__name__
            if name not in definitions:
                definitions[name] = {}
                record_fields = fields(hint)
                names = [item.name for item in record_fields]
                hints = _hints(hint)
                definitions[name] = {
                    "type": "object",
                    "additionalProperties": False,
                    "required": sorted(item.name for item in record_fields
                                       if not _optional_field(item)),
                    "properties": {field: schema_for(hints[field]) for field in sorted(names)},
                }
            return {"$ref": f"#/$defs/{name}"}
        return {str: {"type": "string"}, bool: {"type": "boolean"}, int: {"type": "integer"},
                float: {"type": "number"}}[hint]

    root = schema_for(ResultsFile)
    definitions["ProcessingRef"]["if"] = {"properties": {"stage": {"enum": ["extraction"]}}}
    definitions["ProcessingRef"]["else"] = {"properties": {"text_layout": {"type": "null"}}}
    definitions["Passage"]["properties"]["page_outcome"]["description"] = (
        "A not_found outcome requires a PDF. Retained citations have match_basis unverified, "
        "pages equal to cited_pages, and empty found_pages. Uncited and legacy removed-page "
        "passages have match_basis not_found and empty pages and found_pages."
    )
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "marketsrecon/results_schema.json",
        "title": "Markets Recon authoritative results",
        "$ref": root["$ref"],
        "$defs": {name: definitions[name] for name in sorted(definitions)},
    }


# --------------------------------------------------------------------------- #
# Identifier scheme: content-sha256-v1
# --------------------------------------------------------------------------- #


def _canonical(value: Any) -> str:
    return json.dumps(to_plain(value), sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _hash(prefix: str, value: Any) -> str:
    return f"{prefix}_{hashlib.sha256(_canonical(value).encode('utf-8')).hexdigest()[:32]}"


_IDENTITY_FOLDS = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u00ad": None,
    **{dash: "-" for dash in "\u2010\u2011\u2012\u2013\u2014\u2015\u2212"},
})


def normalized_spans(spans: Iterable[str]) -> list[str]:
    """Evidence spans as identity sees them: spacing and typography folded, words,
    numbers and order kept. Deliberately not the quote matcher's normalization: that
    one drops hyphens inside words, which would make `3-5%` and `35%` one identity,
    and it can change when matching is tuned."""
    folded = (" ".join(unicodedata.normalize("NFKC", span).translate(_IDENTITY_FOLDS).split()) for span in spans)
    return [span for span in folded if span]


def batch_id(label: str, document_version_ids: Iterable[str]) -> str:
    return _hash("bat", {"label": label, "documents": sorted(set(document_version_ids))})


def document_version_id(source_id: str, source_sha256: str, pdf_sha256: str | None) -> str:
    return _hash("doc", {"source_id": source_id, "source": source_sha256, "pdf": pdf_sha256})


def evidence_key(source_sha256: str, pdf_sha256: str | None, spans: Iterable[str]) -> str:
    """The same text in the same files, whichever call cites it. It hashes the files
    rather than the document id, so it survives a changed title or source id."""
    return _hash("evk", {"source": source_sha256, "pdf": pdf_sha256, "spans": normalized_spans(spans)})


def candidate_id(
    document_version: str, chunk_id: str, sub_asset_class: str, view: str, spans: Iterable[str], occurrence: int
) -> str:
    """Reasoning and locator wording are left out: a rerun that restates the same
    call on the same evidence keeps its identity."""
    return _hash(
        "can",
        {
            "document": document_version,
            "chunk": chunk_id,
            "leaf": sub_asset_class,
            "view": view,
            "spans": normalized_spans(spans),
            "occurrence": occurrence,
        },
    )


def call_id(candidate: str) -> str:
    return _hash("cal", candidate)


def passage_id(candidate: str) -> str:
    return _hash("pas", candidate)


def decision_id(
    stage: str, kind: str, members: Iterable[tuple[str, Iterable[str]]], *,
    verdict: str = "", rule: str = "", canonical_leaf: str | None = None,
) -> str:
    """`members` is (role, call ids). Order and model wording do not count."""
    return _hash(
        "dec",
        {
            "stage": stage,
            "kind": kind,
            "members": sorted([role, sorted(calls)] for role, calls in members),
            "verdict": verdict,
            "rule": rule,
            "canonical_leaf": canonical_leaf,
        },
    )


def result_id(firm_key: str, sub_asset_class: str, view: str, contributing_call_ids: Iterable[str]) -> str:
    """Changes exactly when the view, the leaf or the contributing calls change.
    Those are the changes that require an analyst to reconfirm."""
    return _hash(
        "res",
        {"firm": firm_key, "leaf": sub_asset_class, "view": view, "calls": sorted(set(contributing_call_ids))},
    )


def failure_id(
    reason_code: str, stage: str, source_ref: str, chunk_id: str, *,
    candidate: str | None, decision: str | None, occurrence: int,
) -> str:
    return _hash(
        "fai",
        {
            "code": reason_code,
            "stage": stage,
            "source": source_ref,
            "chunk": chunk_id,
            "candidate": candidate,
            "decision": decision,
            "occurrence": occurrence,
        },
    )


def processing_id(
    stage: str, code_commit: str, working_tree_clean: bool | None, implementation_sha256: str,
    taxonomy_sha256: str, prompt_sha256: dict[str, str], model_settings: Iterable[ModelSetting],
    text_layout: str | None = None,
) -> str:
    return _hash(
        "prc",
        {
            "stage": stage,
            "commit": code_commit,
            "clean": working_tree_clean,
            "implementation": implementation_sha256,
            "taxonomy": taxonomy_sha256,
            "prompts": prompt_sha256,
            "models": sorted(_canonical(item) for item in model_settings),
            **({"text_layout": text_layout} if text_layout is not None else {}),
        },
    )


def result_version(
    result: AuthoritativeResult,
    passages: dict[str, Passage],
    calls: dict[str, ValidatedCall],
    candidates: dict[str, Candidate],
) -> str:
    """Hash of everything authoritative about a result, its passages and its calls. A
    changed page, checker answer or score changes this while `result_id` stands, so
    the planned analyst overlay can tell material changes from others. Display
    strings, model wording, ordering, the overlay reference and processing references
    do not count, so a code commit that changes no output keeps every version."""
    lineage = result.lineage
    return _hash(
        "ver",
        {
            "result_id": result.result_id,
            "firm": [result.firm, result.firm_key],
            "taxonomy": [result.sub_asset_class, result.asset_class_category, result.canva_groupings, result.asset_class],
            "view": result.view,
            "score": [result.confidence, result.band, result.basis, result.checker_strength, result.call_language, result.quote_match],
            "review": [result.review_status, [[r.code, r.severity, r.stage, r.scope, r.passage_id, r.decision_id] for r in result.review_reasons]],
            "resolution": result.resolution,
            "origin": result.evidence_origin,
            "lineage": [lineage.primary_call_id, lineage.contributing_call_ids, lineage.displaced_call_ids, lineage.decision_ids],
            "passages": [_passage_fingerprint(passages[item]) for item in result.passage_ids if item in passages],
            "calls": [_call_fingerprint(calls[item], candidates) for item in lineage.contributing_call_ids if item in calls],
            **({"scope": result.scope} if result.scope is not None else {}),
            **({"horizon": result.horizon} if result.horizon is not None else {}),
            **({"qualifiers": sorted((to_plain(q) for q in result.qualifiers), key=_canonical)}
               if result.qualifiers else {}),
        },
    )


def _passage_fingerprint(passage: Passage) -> list[Any]:
    checker = passage.checker
    locator = passage.locator
    return [
        passage.passage_id,
        passage.document_version_id,
        passage.source_title,
        passage.evidence_key,
        passage.evidence_kind,
        list(passage.spans),
        list(locator.cited_pages),
        list(locator.pages),
        list(locator.found_pages),
        locator.region_label,
        to_plain(locator.char_span),
        passage.match_basis,
        passage.page_outcome,
        passage.evidence_origin,
        passage.quote_match,
        [checker.status, checker.supports_view, checker.forward_looking, checker.asset_match, checker.evidence_strength],
    ]


def _call_fingerprint(call: ValidatedCall, candidates: dict[str, Candidate]) -> list[Any]:
    candidate = candidates.get(call.candidate_id)
    facts = [] if candidate is None else [
        candidate.taxonomy_match, candidate.call_language, candidate.conflict, candidate.basis,
        candidate.delta_value, candidate.delta_unit, candidate.region_specific,
    ]
    if candidate is not None and (candidate.scope is not None or candidate.horizon is not None):
        facts.append([candidate.scope, candidate.horizon])
    return [
        call.call_id, call.confidence, call.band, call.review_status, call.effective_call_language,
        call.read_quality_ok, call.evidence_degraded, call.visual_unverified_by_text, list(call.score_caps), facts,
    ]


# Left out of the content hash: when and by what the file was made, and the overlay
# pointer. Two runs that reach the same machine content share one version, so a
# no-op code commit does not mark summaries stale.
_NOT_CONTENT = frozenset({
    "generated_at", "model_record", "visual_verifier_record", "content_sha256", "decision_ref",
    "batch", "processing", "processing_id", "processing_ids",
})


def _strip_run_scoped(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _strip_run_scoped(item) for key, item in value.items() if key not in _NOT_CONTENT}
    if isinstance(value, list):
        return [_strip_run_scoped(item) for item in value]
    return value


def content_sha256(results: ResultsFile) -> str:
    """The results-file version summaries record. Any run that reaches the same machine
    content has the same version, whatever its time, label, code commit or attempts."""
    return hashlib.sha256(_canonical(_strip_run_scoped(to_plain(results))).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# Derivations. Producers and validators call these so the rule lives in one place.
# --------------------------------------------------------------------------- #

_SEVERITY_RANK = {"info": 0, "review": 1, "strong_review": 2}


def derive_review_status(reasons: Iterable[ReviewReason]) -> str:
    """The strongest severity among the reasons. `info` never raises the status."""
    top = max((_SEVERITY_RANK[reason.severity] for reason in reasons), default=0)
    return {0: "none", 1: "review", 2: "strong_review"}[top]


def _checker_unclear_needs_review(view: str, checker_status: str, unclear_fields: tuple[str, ...]) -> bool:
    return checker_status == "unclear" and (
        view != "UNCERTAIN" or "supports_view" in unclear_fields or "asset_match" in unclear_fields
    )


def derive_call_review_status(*, confidence: int, conflict: bool, view: str, checker_status: str,
                              checker_unclear_fields: tuple[str, ...] = (),
                              legacy_uncertain_review: bool = False) -> str:
    """Apply the recorded checker's answers without changing the confidence score."""
    if confidence < 50:
        return "strong_review"
    if (conflict or checker_status == "missing" or (view == "UNCERTAIN" and legacy_uncertain_review)
            or _checker_unclear_needs_review(view, checker_status, checker_unclear_fields)):
        return "review"
    return "none"


def derive_score_caps(*, candidate: Candidate, call: ValidatedCall, checker: CheckerFields) -> set[str]:
    """Every rule that held this call's score below High, from stored facts."""
    caps: set[str] = set()
    if call.evidence_degraded:
        caps.add("degraded_evidence")
    if call.visual_unverified_by_text and checker.status != "confirmed":
        caps.add("visual_unconfirmed")
    if candidate.basis in ("forecast_delta", "inferred"):
        caps.add(candidate.basis)
    if checker.status in ("unclear", "missing"):
        caps.add("checker_unconfirmed")
    if checker.status == "confirmed" and checker.evidence_strength == "thin":
        caps.add("checker_thin")
    return caps


# Reasons that state a fact about one call. Each is present on a result exactly when the
# fact holds for a contributing call, so the structured record cannot disagree with it.
FACT_REASON_CODES = frozenset({
    "low_confidence", "within_source_conflict", "uncertain_view", "checker_unclear", "checker_missing",
    "checker_thin", "basis_inferred", "basis_forecast_delta", "evidence_degraded", "visual_unverified_by_text",
    "call_language_downgraded", "page_corrected", "page_added", "page_removed_ambiguous", "page_not_verified",
    "page_removed_not_found",
})


def required_call_reasons(*, candidate: Candidate, call: ValidatedCall, passage: Passage) -> tuple[str, ...]:
    """Every fact reason one contributing call leaves on its result. The source
    producer and the validator both call this, so they share one rule."""
    codes = []
    status = passage.checker.status
    if call.confidence < 50:
        codes.append("low_confidence")
    if candidate.conflict:
        codes.append("within_source_conflict")
    if candidate.view == "UNCERTAIN":
        codes.append("uncertain_view")
    if (_checker_unclear_needs_review(candidate.view, status, passage.checker.unclear_fields)
            or (status == "unclear" and call.review_policy is None)):
        codes.append("checker_unclear")
    if status == "missing":
        codes.append("checker_missing")
    if status == "confirmed" and passage.checker.evidence_strength == "thin":
        codes.append("checker_thin")
    if candidate.basis == "inferred":
        codes.append("basis_inferred")
    if candidate.basis == "forecast_delta":
        codes.append("basis_forecast_delta")
    if call.evidence_degraded:
        codes.append("evidence_degraded")
    if call.visual_unverified_by_text:
        codes.append("visual_unverified_by_text")
    if call.effective_call_language != candidate.call_language:
        codes.append("call_language_downgraded")
    outcome = passage.page_outcome
    if outcome == "corrected":
        codes.append("page_corrected")
    elif outcome == "added":
        codes.append("page_added")
    elif outcome == "ambiguous" and passage.locator.cited_pages:
        codes.append("page_removed_ambiguous")
    elif outcome == "not_found" and passage.locator.cited_pages:
        codes.append("page_not_verified" if passage.match_basis == "unverified" else "page_removed_not_found")
    return tuple(codes)


def derive_row_origin(origins: Iterable[str]) -> str:
    """`pdf` when every passage was read from the PDF, `both` when some were."""
    values = list(origins)
    if values and all(origin == "pdf" for origin in values):
        return "pdf"
    return "both" if "pdf" in values else "markdown"


def locator_problems(passage: Passage) -> list[str]:
    """Pages, match basis and outcome must agree. Reads structured fields only."""
    locator = passage.locator
    cited, pages, found = locator.cited_pages, locator.pages, locator.found_pages
    basis, outcome = passage.match_basis, passage.page_outcome
    name = f"passage {passage.passage_id}"
    problems: list[str] = []
    if basis in ("whole_page", "columns"):
        if len(pages) != 1 or found != pages:
            problems.append(f"{name}: a {basis} match needs one page, equal to the found page")
        if outcome == "confirmed":
            if cited != pages:
                problems.append(f"{name}: a confirmed page must equal the cited pages")
        elif outcome == "corrected":
            if not cited or cited == pages:
                problems.append(f"{name}: a corrected page must differ from a cited page")
        elif outcome == "added":
            if cited:
                problems.append(f"{name}: an added page must have no cited page")
        else:
            problems.append(f"{name}: page outcome does not fit a {basis} match")
    elif basis == "pdf_read":
        if outcome != "pdf_read" or not pages or pages != cited or found:
            problems.append(f"{name}: a pdf_read passage keeps its cited pages and finds none")
    elif basis == "unverified":
        if outcome == "not_found" and not cited:
            problems.append(f"{name}: an unverified not_found passage needs a cited page")
        if outcome not in ("no_pdf", "not_checked", "not_found") or pages != cited or found:
            problems.append(f"{name}: an unverified passage keeps the cited pages and finds none")
    elif basis == "ambiguous":
        if outcome != "ambiguous" or pages or len(found) < 2:
            problems.append(f"{name}: an ambiguous passage has no page and several found pages")
    elif basis == "not_found":
        if outcome != "not_found" or pages or found:
            problems.append(f"{name}: a not_found passage has no page and no found pages")
    if basis == "pdf_read" and passage.evidence_origin != "pdf":
        problems.append(f"{name}: a pdf_read passage has evidence origin pdf")
    if passage.evidence_origin == "pdf" and basis != "pdf_read" and outcome != "not_checked":
        problems.append(f"{name}: a pdf-origin passage is pdf_read, or lost before the page check")
    span = locator.char_span
    if span is not None and span.end <= span.start:
        problems.append(f"{name}: empty character span")
    return problems


def checker_problems(passage: Passage) -> list[str]:
    checker = passage.checker
    answers = [checker.supports_view, checker.forward_looking, checker.asset_match]
    name = f"passage {passage.passage_id}"
    if checker.status in ("off", "missing"):
        if any(answer is not None for answer in answers) or checker.evidence_strength is not None:
            return [f"{name}: checker {checker.status} carries no answers"]
        return []
    if any(answer is None for answer in answers):
        return [f"{name}: checker {checker.status} needs all three answers"]
    if checker.status == "confirmed" and any(answer != "pass" for answer in answers):
        return [f"{name}: a confirmed checker has all answers pass"]
    if checker.status == "confirmed" and checker.evidence_strength is None:
        return [f"{name}: a confirmed checker has an effective evidence strength"]
    if checker.status == "unclear" and "unclear" not in answers:
        return [f"{name}: an unclear checker has an unclear answer"]
    return []


# --------------------------------------------------------------------------- #
# Strict cross-record validation
# --------------------------------------------------------------------------- #


def _duplicates(values: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    repeated: list[str] = []
    for value in values:
        if value in seen:
            repeated.append(value)
        seen.add(value)
    return repeated


@lru_cache(maxsize=1)
def _locked_taxonomy() -> Taxonomy:
    return load_taxonomy()


def firm_leaf_problems(pairs: Iterable[tuple[str, str]]) -> list[str]:
    """Name each normalized firm and taxonomy leaf that has multiple rows."""
    counts = Counter((normalize_firm(firm), leaf_key(leaf)) for firm, leaf in pairs)
    return [
        f"multiple results for firm {firm!r} and leaf {leaf!r} ({count} rows)"
        for (firm, leaf), count in sorted(counts.items()) if count > 1
    ]


def validate_results(results: ResultsFile, *, taxonomy: Taxonomy | None = None) -> None:
    """Raise `ResultsValidationError` listing every broken rule. A writer and a reader
    run the same checks, so a file that passes here also loads."""
    problems = results_problems(results, taxonomy=taxonomy)
    if problems:
        raise ResultsValidationError(problems)


def results_problems(results: ResultsFile, *, taxonomy: Taxonomy | None = None) -> list[str]:
    """Every broken rule. Labels are checked against the locked taxonomy unless a test
    supplies another. Shape comes first, so typed records get the decoder's checks too."""
    locked = taxonomy if taxonomy is not None else _locked_taxonomy()
    try:
        decode(ResultsFile, to_plain(results))
    except ResultsValidationError as exc:
        return list(exc.problems)
    context = _Context(results)
    problems = list(context.problems)
    problems += _batch_problems(results, context)
    problems += _document_problems(results)
    problems += _candidate_problems(results, context)
    problems += _call_problems(results, context, locked)
    problems += _passage_problems(results, context)
    problems += _decision_problems(results, context, locked)
    problems += _result_problems(results, context, locked)
    problems += _failure_problems(results, context)
    problems += _accounting_problems(results, context)
    problems += _qualifier_problems(results, context)
    return problems


class _Context:
    """Indexes by identifier, and duplicate-identifier problems found on the way."""

    def __init__(self, results: ResultsFile) -> None:
        self.problems: list[str] = []
        self.processing = self._index("processing", results.processing, "processing_id")
        self.documents = self._index("document", results.documents, "document_version_id")
        self.candidates = self._index("candidate", results.candidates, "candidate_id")
        self.calls = self._index("validated call", results.validated_calls, "call_id")
        self.passages = self._index("passage", results.passages, "passage_id")
        self.decisions = self._index("decision", results.decisions, "decision_id")
        self.results = self._index("result", results.results, "result_id")
        self.failures = self._index("failure", results.failures, "failure_id")
        self.call_results: dict[str, list[AuthoritativeResult]] = {}
        self.displaced_calls: set[str] = set()
        for result in results.results:
            self.displaced_calls.update(result.lineage.displaced_call_ids)
            for call in result.lineage.contributing_call_ids:
                self.call_results.setdefault(call, []).append(result)
        self.group_firms: dict[str, set[str]] = {}
        for document in results.documents:
            if document.group_id is not None:
                self.group_firms.setdefault(document.group_id, set()).add(document.firm_key)
        self.hard_failed = {
            failure.candidate_id for failure in results.failures
            if failure.reason_code in _NO_CALL_FAILURES and failure.candidate_id
        }

    def _index(self, label: str, records: Iterable[Any], key: str) -> dict[str, Any]:
        records = tuple(records)
        identifiers = [getattr(record, key) for record in records]
        for repeated in _duplicates(identifiers):
            self.problems.append(f"{label} id {repeated} appears more than once")
        return dict(zip(identifiers, records))


def _batch_problems(results: ResultsFile, context: _Context) -> list[str]:
    problems: list[str] = []
    if results.schema_version != SCHEMA_VERSION:
        problems.append("schema_version is not supported")
    if results.id_scheme != ID_SCHEME:
        problems.append("id_scheme is not supported")
    if results.batch.batch_id != batch_id(results.batch.label, context.documents):
        problems.append("batch id does not match its label and documents")
    if results.content_sha256 != content_sha256(results):
        problems.append("content_sha256 does not match the file content")
    if any(result.decision_ref is not None for result in results.results):
        problems.append("the machine writer leaves decision_ref null: no hash covers it")
    for ref in results.processing:
        if ref.text_layout is not None and ref.stage != "extraction":
            problems.append(f"processing {ref.processing_id}: only extraction may specify a text layout")
        expected = processing_id(
            ref.stage, ref.code_commit, ref.working_tree_clean, ref.implementation_sha256,
            ref.taxonomy_sha256, ref.prompt_sha256, ref.model_settings, ref.text_layout,
        )
        if ref.processing_id != expected:
            problems.append(f"processing {ref.processing_id}: id does not match its content")
    return problems


def _document_problems(results: ResultsFile) -> list[str]:
    problems: list[str] = []
    for document in results.documents:
        name = f"document {document.document_version_id}"
        expected = document_version_id(document.source_id, document.source_sha256, document.pdf_sha256)
        if document.document_version_id != expected:
            problems.append(f"{name}: id does not match its source and content hashes")
        if document.firm_key != normalize_firm(document.firm):
            problems.append(f"{name}: firm key does not match the firm")
        if (document.pdf_sha256 is None) != (document.pdf_page_count is None):
            problems.append(f"{name}: a PDF needs both a hash and a page count")
        if document.pdf_sha256 is None and (document.flagged_pages or document.scrambled_pages or document.ocr_pages):
            problems.append(f"{name}: page flags need a PDF")
        limit = document.pdf_page_count
        if limit is not None and any(
            page > limit for page in (*document.flagged_pages, *document.scrambled_pages, *document.ocr_pages)
        ):
            problems.append(f"{name}: a flagged page is past the end of the PDF")
    return problems


def _candidate_problems(results: ResultsFile, context: _Context) -> list[str]:
    problems: list[str] = []
    for candidate in results.candidates:
        name = f"candidate {candidate.candidate_id}"
        if candidate.document_version_id not in context.documents:
            problems.append(f"{name}: unknown document version")
        if candidate.processing_id not in context.processing:
            problems.append(f"{name}: unknown processing reference")
        if not candidate.evidence_spans or not all(span.strip() for span in candidate.evidence_spans):
            problems.append(f"{name}: needs non-empty evidence spans")
        expected = candidate_id(
            candidate.document_version_id, candidate.chunk.chunk_id, candidate.sub_asset_class,
            candidate.view, candidate.evidence_spans, candidate.occurrence,
        )
        if candidate.candidate_id != expected:
            problems.append(f"{name}: id does not match its content")
        if (candidate.basis == "forecast_delta") != (candidate.delta_value is not None):
            problems.append(f"{name}: delta value goes with basis forecast_delta only")
        if (candidate.delta_value is None) != (candidate.delta_unit is None):
            problems.append(f"{name}: delta value and unit go together")
        chunk = candidate.chunk
        if chunk.kind == "text_chars":
            if chunk.pages or chunk.char_start is None or chunk.char_end is None or chunk.char_end < chunk.char_start:
                problems.append(f"{name}: a text chunk has a character range and no pages")
        elif not chunk.pages or chunk.char_start is not None or chunk.char_end is not None:
            problems.append(f"{name}: a page chunk has pages and no character range")
    return problems


def _call_problems(results: ResultsFile, context: _Context, taxonomy: Taxonomy) -> list[str]:
    problems: list[str] = []
    seen_candidates = _duplicates(call.candidate_id for call in results.validated_calls)
    for repeated in seen_candidates:
        problems.append(f"candidate {repeated}: has more than one validated call")
    for call in results.validated_calls:
        name = f"call {call.call_id}"
        candidate = context.candidates.get(call.candidate_id)
        if candidate is None:
            problems.append(f"{name}: unknown candidate")
            continue
        if call.call_id != call_id(call.candidate_id):
            problems.append(f"{name}: id does not match its candidate")
        if call.passage_id != passage_id(call.candidate_id):
            problems.append(f"{name}: passage id does not match its candidate")
        passage = context.passages.get(call.passage_id)
        if passage is None:
            problems.append(f"{name}: unknown passage")
        if call.processing_id not in context.processing:
            problems.append(f"{name}: unknown processing reference")
        if call.band != score_band(call.confidence):
            problems.append(f"{name}: band does not match the confidence score")
        if call.score_caps and call.confidence > CHECKER_UNCONFIRMED_CAP:
            problems.append(f"{name}: a capped score must stay below High")
        if call.candidate_id in context.hard_failed:
            problems.append(f"{name}: a hard validation failure has no validated call")
        if candidate.taxonomy_match == "none" or not taxonomy.is_valid_label(candidate.sub_asset_class):
            problems.append(f"{name}: a validated call needs a locked taxonomy leaf")
        if call.effective_call_language != effective_call_language(candidate)[0]:
            problems.append(f"{name}: effective call language does not follow its candidate")
        if candidate.evidence_kind != "prose" and not candidate.region_specific:
            problems.append(f"{name}: table or visual evidence needs a specific locator")
        if call.visual_unverified_by_text and candidate.evidence_kind == "prose":
            problems.append(f"{name}: only table or visual evidence can be unverified by text")
        if passage is not None:
            if set(call.score_caps) != derive_score_caps(candidate=candidate, call=call, checker=passage.checker):
                problems.append(f"{name}: score caps do not follow their causes")
            if passage.quote_match in ("subsequence", "key_tokens", "visual") and not call.evidence_degraded:
                problems.append(f"{name}: a relaxed quote match must be marked degraded")
            expected = derive_call_review_status(
                confidence=call.confidence, conflict=candidate.conflict,
                view=candidate.view, checker_status=passage.checker.status,
                checker_unclear_fields=passage.checker.unclear_fields,
                legacy_uncertain_review=call.review_policy is None,
            )
            if call.review_status != expected:
                problems.append(f"{name}: review status does not follow the review rule")
    return problems


def _passage_problems(results: ResultsFile, context: _Context) -> list[str]:
    problems: list[str] = []
    for passage in results.passages:
        name = f"passage {passage.passage_id}"
        problems += locator_problems(passage)
        problems += checker_problems(passage)
        call = context.calls.get(passage.call_id)
        if call is None or call.passage_id != passage.passage_id:
            problems.append(f"{name}: not bound to one validated call")
            continue
        candidate = context.candidates.get(call.candidate_id)
        document = context.documents.get(passage.document_version_id)
        if candidate is None or document is None:
            problems.append(f"{name}: unknown candidate or document version")
            continue
        if candidate.document_version_id != passage.document_version_id:
            problems.append(f"{name}: document version differs from its candidate")
        if passage.source_title != document.title:
            problems.append(f"{name}: source title differs from its document version")
        if passage.evidence_key != evidence_key(document.source_sha256, document.pdf_sha256, passage.spans):
            problems.append(f"{name}: evidence key does not match its text")
        if passage.spans != candidate.evidence_spans:
            problems.append(f"{name}: spans differ from its candidate")
        if passage.evidence_kind != candidate.evidence_kind:
            problems.append(f"{name}: evidence kind differs from its candidate")
        if passage.locator.cited_pages != candidate.cited_pages:
            problems.append(f"{name}: cited pages differ from its candidate")
        if passage.locator.region_label != candidate.region_label:
            problems.append(f"{name}: region label differs from its candidate")
        if (passage.evidence_origin == "pdf") != (candidate.chunk.kind == "paired_pdf_pages"):
            problems.append(f"{name}: evidence origin does not match the chunk it was read from")
        if passage.quote_match == "none" and passage.evidence_kind == "prose":
            problems.append(f"{name}: a prose passage needs a quote match tier")
        limit = document.pdf_page_count
        if limit is not None and passage.match_basis in ("whole_page", "columns", "pdf_read"):
            if any(page > limit for page in passage.locator.pages):
                problems.append(f"{name}: a verified page is past the end of the PDF")
        if passage.evidence_origin == "pdf":
            if not set(passage.locator.pages) <= set(candidate.chunk.pages):
                problems.append(f"{name}: a pdf-read page is outside the chunk it was read from")
            if not set(passage.locator.pages) <= set(document.flagged_pages):
                problems.append(f"{name}: a pdf-read page was not flagged for reading")
        elif document.pdf_sha256 is None and (passage.match_basis != "unverified" or passage.page_outcome == "not_found"):
            problems.append(f"{name}: a page-checked passage needs a PDF")
    return problems


# Exact-pass decisions whose `superseded` members lose their passages.
_EXACT_SUPERSEDE_KINDS = frozenset({"reconcile_exact_precedence"}) | RULE_DECISION_KINDS


def _settled_view(decision: Decision) -> str | None:
    """The view a conflict decision settles its leaf on, or None for other kinds."""
    if decision.kind in TEXT_DECISION_KINDS:
        return "UNCERTAIN" if decision.verdict == "cannot_tell" else decision.verdict
    if decision.kind == "reconcile_exact_rule_uncertain":
        return "UNCERTAIN"
    if decision.kind == "reconcile_exact_rule_resolved":
        return next((member.view for member in decision.members if member.role == "winner"), None)
    return None


def _rule_decision_problems(decision: Decision, name: str) -> list[str]:
    """What each conflict rule must have kept, and the count rule's vote over the
    retained rows, UNCERTAIN included. Recency's date order is the reconciler's:
    a row's date can come from source-group metadata this file does not carry."""
    problems: list[str] = []
    retained = [member for member in decision.members if member.role in _RETAINED_ROLES]
    superseded = [member for member in decision.members if member.role == "superseded"]
    if decision.verdict or decision.model_record is not None:
        problems.append(f"{name}: the conflict rule records no model verdict")
    if decision.rule.startswith("recency") != bool(superseded):
        problems.append(f"{name}: only a recency rule supersedes rows, and it must supersede at least one")
    base = decision.rule.removeprefix("recency_")
    retained_views = {member.view for member in retained}
    if decision.rule == "recency" and len(retained_views) != 1:
        problems.append(f"{name}: a recency decision keeps the newest document's single view")
    if base == "two_row_conflict" and (len(retained) != 2 or len(retained_views) != 2):
        problems.append(f"{name}: a two-row conflict keeps two rows with different views")
    if base in ("majority_view", "majority_tie") and (len(retained) < 3 or len(retained_views) < 2):
        problems.append(f"{name}: the count rule keeps three or more rows with conflicting views")
    votes = sorted(Counter(member.view for member in retained).values(), reverse=True)
    tied = len(votes) > 1 and votes[0] == votes[1]
    winner = next((member for member in decision.members if member.role == "winner"), None)
    if base == "majority_view" and (tied or winner is None or sum(
            member.view == winner.view for member in retained) != votes[0]):
        problems.append(f"{name}: the kept view must be the single most common retained view")
    if base == "majority_tie" and not tied:
        problems.append(f"{name}: a tie needs two views sharing the most retained rows")
    return problems


def _decision_problems(results: ResultsFile, context: _Context, taxonomy: Taxonomy) -> list[str]:
    problems: list[str] = []
    for decision in results.decisions:
        name = f"decision {decision.decision_id}"
        if decision.processing_id not in context.processing:
            problems.append(f"{name}: unknown processing reference")
        if decision.stage != _decision_stage(decision.kind):
            problems.append(f"{name}: stage does not fit the decision kind")
        if not decision.members:
            problems.append(f"{name}: has no members")
        allowed = _ROLES_BY_KIND[decision.kind]
        for member in decision.members:
            if member.role not in allowed:
                problems.append(f"{name}: member role does not fit the decision kind")
            if member.primary_call_id not in member.call_ids:
                problems.append(f"{name}: a member's primary call must be one of its calls")
            for call in member.call_ids:
                if call not in context.calls:
                    problems.append(f"{name}: unknown member call")
            primary = context.calls.get(member.primary_call_id)
            if primary is not None and (primary.confidence != member.confidence or primary.band != member.band):
                problems.append(f"{name}: member score differs from its primary call")
            candidate = context.candidates.get(primary.candidate_id) if primary is not None else None
            if candidate is not None and (candidate.sub_asset_class, candidate.view, candidate.basis) != (
                member.sub_asset_class, member.view, member.basis,
            ):
                problems.append(f"{name}: member leaf, view or basis differs from its primary call")
            loses = member.role in _LOSING_ROLES or (
                member.role == "superseded" and decision.kind in _EXACT_SUPERSEDE_KINDS
            )
            if loses and any(call in context.call_results for call in member.call_ids):
                problems.append(f"{name}: a member that lost cannot contribute to a result")
            # Only a shared-evidence row can lose afterwards: the exact pass runs once, and
            # the near-leaf pass keeps every passage it merges.
            held = any(call in context.call_results for call in member.call_ids) or (
                decision.kind == "assembly_shared_evidence_failed"
                and any(call in context.displaced_calls for call in member.call_ids)
            )
            if member.role == "kept_unresolved" and not held:
                problems.append(f"{name}: an open view must stay represented by a result")
        winners = sum(1 for member in decision.members if member.role == "winner")
        if decision.kind in _ONE_WINNER_KINDS and (winners != 1 or len(decision.members) < 2):
            problems.append(f"{name}: needs exactly one winner and at least one other member")
        if decision.rule not in _RULES_BY_KIND.get(decision.kind, frozenset({""})):
            problems.append(f"{name}: rule does not fit the decision kind")
        if decision.verdict not in _VERDICTS_BY_KIND.get(decision.kind, frozenset({""})):
            problems.append(f"{name}: verdict does not fit the decision kind")
        if decision.kind == "reconcile_exact_unresolved" and (decision.rule == "") != (decision.verdict == "distinct_claims"):
            problems.append(f"{name}: an open exact decision has rule needs_human unless the claims are distinct")
        near_leaf = decision.kind.startswith("reconcile_near_leaf")
        if not near_leaf and (decision.lanes or decision.token_overlap):
            problems.append(f"{name}: lanes and overlap belong to near-leaf decisions")
        if decision.canonical_leaf is not None and not taxonomy.is_valid_label(decision.canonical_leaf):
            problems.append(f"{name}: canonical leaf is not a locked taxonomy leaf")
        names_leaf = decision.kind in ("reconcile_near_leaf_merge", "reconcile_near_leaf_supersede")
        if not names_leaf and decision.canonical_leaf is not None:
            problems.append(f"{name}: only a near-leaf merge names a canonical leaf")
        if names_leaf and decision.canonical_leaf is not None and decision.canonical_leaf not in {
            member.sub_asset_class for member in decision.members
        }:
            problems.append(f"{name}: the canonical leaf must belong to a merge member")
        if decision.kind in UNRESOLVED_DECISION_KINDS and len(decision.members) < 2:
            problems.append(f"{name}: an unresolved decision has at least two members")
        if decision.kind == "reconcile_near_leaf_merge" and len({m.view for m in decision.members}) != 1:
            problems.append(f"{name}: a near-leaf merge has one view; conflicting views are a supersede")
        if decision.kind == "reconcile_exact_merge" and len({m.view for m in decision.members}) != 1:
            problems.append(f"{name}: an exact merge has one view")
        if decision.kind == "reconcile_exact_distinct" and (
            len(decision.members) < 2 or len({(m.sub_asset_class, m.view) for m in decision.members}) != 1
        ):
            problems.append(f"{name}: an exact distinct decision has at least two members with one leaf and view")
        if decision.kind in VIEW_DECISION_KINDS:
            leaves = {member.sub_asset_class for member in decision.members}
            views = {member.view for member in decision.members}
            if len(leaves) != 1 or len(views) < 2:
                problems.append(f"{name}: a conflict decision needs conflicting views on one leaf")
            if decision.kind == "reconcile_exact_text_resolved" and decision.model_record is None:
                problems.append(f"{name}: a definite text judgment needs a recorded response")
            if decision.kind in RULE_DECISION_KINDS:
                problems += _rule_decision_problems(decision, name)
            retained = [member for member in decision.members if member.role in _RETAINED_ROLES]
            held = [context.call_results.get(cid, []) for member in retained for cid in member.call_ids]
            if (not held or any(len(items) != 1 for items in held)
                    or len({items[0].result_id for items in held}) != 1
                    or (holder := held[0][0]).view != _settled_view(decision)
                    or holder.sub_asset_class not in leaves
                    or decision.decision_id not in holder.lineage.decision_ids):
                problems.append(f"{name}: its evidence and settled view must stay together in one result on that leaf")
        if decision.kind in ("reconcile_exact_precedence", "reconcile_near_leaf_supersede") and len({m.view for m in decision.members}) < 2:
            problems.append(f"{name}: a supersede needs conflicting views")
        if decision.kind in ("assembly_same_view", "reconcile_exact_merge", "reconcile_near_leaf_merge"):
            if any(m.role == "winner" and m.confidence != max(x.confidence for x in decision.members) for m in decision.members):
                problems.append(f"{name}: a same-view winner has the highest score")
        if decision.kind == "assembly_stated_over_implied":
            problems += _stated_over_implied_problems(decision, name)
        if decision.kind == "reconcile_near_leaf_merge" and not decision.canonical_leaf:
            problems.append(f"{name}: a near-leaf merge names a canonical leaf")
        if decision.kind == "reconcile_near_leaf_supersede" and not decision.canonical_leaf:
            problems.append(f"{name}: a near-leaf supersede names a canonical leaf")
        expected = decision_id(
            decision.stage, decision.kind, [(m.role, m.call_ids) for m in decision.members],
            verdict=decision.verdict, rule=decision.rule, canonical_leaf=decision.canonical_leaf,
        )
        if decision.decision_id != expected:
            problems.append(f"{name}: id does not match its content")
    return problems


def _stated_over_implied_problems(decision: Decision, name: str) -> list[str]:
    """Stated beats inferred: a stated winner, and at least one inferred challenge to it."""
    winner = next((member for member in decision.members if member.role == "winner"), None)
    if winner is None:
        return []
    problems: list[str] = []
    if winner.basis != "stated":
        problems.append(f"{name}: the winner must be a stated call")
    challengers = [member for member in decision.members if member.role == "challenger"]
    if not challengers or any(member.basis != "inferred" or member.view == winner.view for member in challengers):
        problems.append(f"{name}: a challenge is an inferred call with a different view")
    if any(member.role == "merged" and member.view != winner.view for member in decision.members):
        problems.append(f"{name}: a retained call shares the winner's view")
    return problems


def _result_problems(results: ResultsFile, context: _Context, taxonomy: Taxonomy) -> list[str]:
    problems = firm_leaf_problems((row.firm, row.sub_asset_class) for row in results.results)
    ordinals = sorted(result.output_ordinal for result in results.results)
    if ordinals != list(range(len(ordinals))):
        problems.append("output ordinals must run 0 to n-1 without gaps")
    for result in results.results:
        problems += _one_result_problems(result, context, taxonomy)
    return problems


def _one_result_problems(result: AuthoritativeResult, context: _Context, taxonomy: Taxonomy) -> list[str]:
    problems: list[str] = []
    name = f"result {result.result_id}"
    lineage = result.lineage
    if result.firm_key != normalize_firm(result.firm):
        problems.append(f"{name}: firm key does not match the firm")
    if not taxonomy.is_valid_label(result.sub_asset_class):
        problems.append(f"{name}: not a locked taxonomy leaf")
    else:
        locked = taxonomy.output_fields_for(result.sub_asset_class)
        if (locked["Asset Class Category"], locked["Canva Groupings"], locked["Asset Class"]) != (
            result.asset_class_category, result.canva_groupings, result.asset_class,
        ):
            problems.append(f"{name}: taxonomy fields differ from the locked leaf")
    if result.band != score_band(result.confidence):
        problems.append(f"{name}: band does not match the confidence score")
    if not result.passage_ids:
        problems.append(f"{name}: needs at least one supporting passage")
    if _duplicates(result.passage_ids):
        problems.append(f"{name}: repeats a passage")
    expected_id = result_id(result.firm_key, result.sub_asset_class, result.view, lineage.contributing_call_ids)
    if result.result_id != expected_id:
        problems.append(f"{name}: id does not match its firm, leaf, view and calls")
    if result.result_version != result_version(result, context.passages, context.calls, context.candidates):
        problems.append(f"{name}: version does not match its content")
    passages = [context.passages.get(item) for item in result.passage_ids]
    if any(passage is None for passage in passages):
        problems.append(f"{name}: unknown passage")
        return problems
    calls_of_passages = [passage.call_id for passage in passages]
    if set(calls_of_passages) != set(lineage.contributing_call_ids) or len(calls_of_passages) != len(lineage.contributing_call_ids):
        problems.append(f"{name}: contributing calls must be exactly its passages' calls")
    if not passages or passages[0].call_id != lineage.primary_call_id:
        problems.append(f"{name}: the first passage must belong to the primary call")
    if set(lineage.contributing_call_ids) & set(lineage.displaced_call_ids):
        problems.append(f"{name}: a call cannot both contribute and be displaced")
    for call in lineage.displaced_call_ids:
        if call not in context.calls:
            problems.append(f"{name}: unknown displaced call")
    for reference in lineage.processing_ids:
        if reference not in context.processing:
            problems.append(f"{name}: unknown processing reference")
    if result.evidence_origin != derive_row_origin(passage.evidence_origin for passage in passages):
        problems.append(f"{name}: row evidence origin must follow its passages")
    for passage in passages:
        document = context.documents.get(passage.document_version_id)
        # An analyst source group may hold firm spellings the join key does not fold; the
        # row then shows its first member's firm, so that firm must be in the group.
        if document is not None and document.firm_key != result.firm_key:
            if result.firm_key not in context.group_firms.get(document.group_id or "", set()):
                problems.append(f"{name}: a passage comes from another firm's document")
    problems += _primary_call_problems(result, context, name)
    problems += _lineage_decision_problems(result, context, name)
    problems += _reason_problems(result, context, name)
    problems += _required_reason_problems(result, context, name)
    problems += _resolution_problems(result, context, name)
    return problems


def _settled_view_calls(result: AuthoritativeResult, context: _Context) -> set[str]:
    """Retained calls of the conflict decisions that settled this result's view."""
    return {
        call_id
        for identifier in result.lineage.decision_ids
        if (decision := context.decisions.get(identifier)) is not None and decision.kind in VIEW_DECISION_KINDS
        and result.view == _settled_view(decision)
        for member in decision.members
        if member.sub_asset_class == result.sub_asset_class and member.role in _RETAINED_ROLES
        for call_id in member.call_ids
    }


def _primary_call_problems(result: AuthoritativeResult, context: _Context, name: str) -> list[str]:
    problems: list[str] = []
    call = context.calls.get(result.lineage.primary_call_id)
    if call is None:
        return [f"{name}: unknown primary call"]
    candidate = context.candidates.get(call.candidate_id)
    passage = context.passages.get(call.passage_id)
    if candidate is None or passage is None:
        return [f"{name}: primary call is incomplete"]
    if result.confidence != call.confidence:
        problems.append(f"{name}: confidence must be the primary call's")
    if result.view != candidate.view and call.call_id not in _settled_view_calls(result, context):
        problems.append(f"{name}: view must be the primary call's or come from a conflict decision")
    if result.basis != candidate.basis:
        problems.append(f"{name}: basis must be the primary call's")
    if result.call_language != call.effective_call_language:
        problems.append(f"{name}: call language must be the primary call's effective language")
    if result.quote_match != passage.quote_match:
        problems.append(f"{name}: quote match must be the primary passage's")
    if result.checker_strength != passage.checker.evidence_strength:
        problems.append(f"{name}: checker strength must be the primary passage's")
    return problems


def _lineage_decision_problems(result: AuthoritativeResult, context: _Context, name: str) -> list[str]:
    problems: list[str] = []
    lineage = result.lineage
    decisions = []
    for item in lineage.decision_ids:
        decision = context.decisions.get(item)
        if decision is None:
            problems.append(f"{name}: unknown decision")
        else:
            decisions.append(decision)
    kinds = {decision.kind for decision in decisions}
    judged = _settled_view_calls(result, context)
    held = set(lineage.contributing_call_ids) | set(lineage.displaced_call_ids)
    merge_decisions = [decision for decision in decisions if decision.kind in MERGE_DECISION_KINDS]
    if len(lineage.contributing_call_ids) > 1 and not merge_decisions:
        problems.append(f"{name}: several contributing calls need a merge decision")
    if lineage.displaced_call_ids and not merge_decisions:
        problems.append(f"{name}: a displaced call needs a decision")
    for decision in merge_decisions:
        retained_roles = (
            _NEAR_LEAF_RETAINED_ROLES if decision.kind == "reconcile_near_leaf_supersede" else _RETAINED_ROLES
        )
        for member in decision.members:
            if not set(member.call_ids) <= held:
                problems.append(f"{name}: a merge member's calls must stay in this result's lineage")
            if member.role in retained_roles and not set(member.call_ids) <= set(lineage.contributing_call_ids):
                problems.append(f"{name}: a retained member's calls must contribute")
            if member.role not in retained_roles and not set(member.call_ids) <= set(lineage.displaced_call_ids):
                problems.append(f"{name}: a member that lost must be displaced")
    for call in lineage.contributing_call_ids:
        record = context.calls.get(call)
        candidate = context.candidates.get(record.candidate_id) if record else None
        if candidate is None:
            problems.append(f"{name}: unknown contributing call")
            continue
        if candidate.sub_asset_class != result.sub_asset_class and not kinds & {
            "reconcile_near_leaf_merge", "reconcile_near_leaf_supersede",
        }:
            problems.append(f"{name}: a call on another leaf needs a near-leaf decision")
        if candidate.view != result.view and call not in judged and "reconcile_near_leaf_supersede" not in kinds:
            problems.append(f"{name}: a call with another view needs a near-leaf supersede or conflict decision")
    if merge_decisions:
        last_stage = max(_STAGE_ORDER.get(decision.stage, 0) for decision in merge_decisions)
        final_winners = {
            member.primary_call_id for decision in merge_decisions if _STAGE_ORDER.get(decision.stage, 0) == last_stage
            for member in decision.members if member.role == "winner"
        }
        if lineage.primary_call_id not in final_winners:
            problems.append(f"{name}: the primary call must be the final merge's winner")
    primary = context.calls.get(lineage.primary_call_id)
    primary_candidate = context.candidates.get(primary.candidate_id) if primary else None
    if primary_candidate is not None and primary_candidate.sub_asset_class != result.sub_asset_class:
        canonical = {
            decision.canonical_leaf for decision in decisions
            if decision.kind in ("reconcile_near_leaf_merge", "reconcile_near_leaf_supersede")
        }
        if result.sub_asset_class not in canonical:
            problems.append(f"{name}: a relabelled leaf must be the near-leaf canonical leaf")
    return problems


def _reason_problems(result: AuthoritativeResult, context: _Context, name: str) -> list[str]:
    problems: list[str] = []
    for reason in result.review_reasons:
        entry = REVIEW_REASONS.get(reason.code)
        if entry is None:
            problems.append(f"{name}: unregistered review reason")
            continue
        expected_severity = entry.severity
        if reason.code == "uncertain_view":
            passage = context.passages.get(reason.passage_id) if reason.passage_id else None
            call = context.calls.get(passage.call_id if passage else result.lineage.primary_call_id)
            if call is not None and call.review_policy is None:
                expected_severity = "review"
        if reason.severity != expected_severity or reason.stage != entry.stage:
            problems.append(f"{name}: reason {reason.code} differs from the registry")
        if (reason.scope == "passage") != (reason.passage_id is not None):
            problems.append(f"{name}: reason {reason.code} scope and passage must agree")
        if reason.passage_id is not None and reason.passage_id not in result.passage_ids:
            problems.append(f"{name}: reason {reason.code} names a passage outside this result")
        if entry.decision_kinds:
            decision = context.decisions.get(reason.decision_id) if reason.decision_id else None
            if decision is None or decision.kind not in entry.decision_kinds:
                problems.append(f"{name}: reason {reason.code} must name its decision")
            elif reason.decision_id not in result.lineage.decision_ids:
                problems.append(f"{name}: reason {reason.code} names a decision outside its lineage")
        elif reason.decision_id is not None:
            problems.append(f"{name}: reason {reason.code} takes no decision")
    if result.review_status != derive_review_status(result.review_reasons):
        problems.append(f"{name}: review status must be the strongest reason severity")
    return problems


def _required_reason_problems(result: AuthoritativeResult, context: _Context, name: str) -> list[str]:
    """Reasons cannot be left off: each fact and decision must leave its reason, or
    dropping a reason would silently unflag a row."""
    problems: list[str] = []
    expected: set[tuple[str, str]] = set()
    for item in result.lineage.contributing_call_ids:
        call = context.calls.get(item)
        candidate = context.candidates.get(call.candidate_id) if call else None
        passage = context.passages.get(call.passage_id) if call else None
        if candidate is None or passage is None:
            continue
        expected.update((code, passage.passage_id) for code in required_call_reasons(candidate=candidate, call=call, passage=passage))
    primary_call = context.calls.get(result.lineage.primary_call_id)
    primary_passage = primary_call.passage_id if primary_call else ""
    stated = {
        (reason.code, reason.passage_id or primary_passage)
        for reason in result.review_reasons if reason.code in FACT_REASON_CODES
    }
    for code, _ in sorted(expected - stated):
        problems.append(f"{name}: a contributing call needs its {code} reason")
    for code, _ in sorted(stated - expected):
        problems.append(f"{name}: reason {code} does not match its call's facts")
    for item in result.lineage.decision_ids:
        decision = context.decisions.get(item)
        if decision is None:
            continue
        codes = _REASONS_BY_KIND.get(decision.kind, frozenset())
        if decision.kind == "reconcile_exact_unresolved":
            codes = frozenset({_UNRESOLVED_EXACT_REASON.get(decision.verdict, "")})
        elif decision.kind == "reconcile_exact_merge" and decision.verdict == "distinct_claims":
            codes = frozenset({"distinct_same_view_merged"})
        if codes and not any(reason.code in codes and reason.decision_id == item for reason in result.review_reasons):
            problems.append(f"{name}: decision {decision.kind} needs its review reason")
    return problems


def _resolution_problems(result: AuthoritativeResult, context: _Context, name: str) -> list[str]:
    problems: list[str] = []
    resolution = result.resolution
    open_decisions = set(resolution.unresolved_decision_ids)
    if (resolution.status == "unresolved") != bool(open_decisions):
        problems.append(f"{name}: unresolved status and its decisions must agree")
    for item in open_decisions:
        decision = context.decisions.get(item)
        if decision is None or decision.kind not in UNRESOLVED_DECISION_KINDS:
            problems.append(f"{name}: an unresolved reference must name an unresolved decision")
        elif item not in result.lineage.decision_ids:
            problems.append(f"{name}: an unresolved decision must be in its lineage")
    has_reason = any(reason.code in UNRESOLVED_REASON_CODES for reason in result.review_reasons)
    if (resolution.status == "unresolved") != has_reason:
        problems.append(f"{name}: unresolved status and an unresolved review reason must agree")
    if resolution.status == "unresolved" and result.review_status == "none":
        problems.append(f"{name}: an unresolved result must be flagged for review")
    # Any call that a still-open decision left open keeps this result open.
    calls = set(result.lineage.contributing_call_ids)
    for decision in context.decisions.values():
        if decision.kind in UNRESOLVED_DECISION_KINDS and decision.decision_id not in open_decisions:
            if any(calls & set(member.call_ids) for member in decision.members):
                problems.append(f"{name}: holds a call left open by a decision it does not name")
    return problems


def _failure_problems(results: ResultsFile, context: _Context) -> list[str]:
    problems: list[str] = []
    for failure in results.failures:
        name = f"failure {failure.failure_id}"
        code = failure.reason_code
        if code not in FAILURE_REASON_CODES:
            problems.append(f"{name}: unregistered failure reason")
        expected_scope = "chunk" if code in _CHUNK_FAILURES else "document" if code in _DOCUMENT_FAILURES else "candidate"
        if failure.scope != expected_scope:
            problems.append(f"{name}: scope does not fit the failure reason")
        if failure.stage != FAILURE_STAGES.get(code):
            problems.append(f"{name}: stage does not fit the failure reason")
        expected = failure_id(
            code, failure.stage, failure.source_ref, failure.chunk_id,
            candidate=failure.candidate_id, decision=failure.decision_id, occurrence=failure.occurrence,
        )
        if failure.failure_id != expected:
            problems.append(f"{name}: id does not match its content")
        if failure.scope == "candidate":
            candidate = context.candidates.get(failure.candidate_id) if failure.candidate_id else None
            if candidate is None:
                problems.append(f"{name}: a candidate failure names its candidate")
        elif failure.candidate_id is not None or failure.call_id is not None:
            problems.append(f"{name}: a {failure.scope} failure names no candidate or call")
        if failure.document_version_id is not None and failure.document_version_id not in context.documents:
            problems.append(f"{name}: unknown document version")
        if code != "ingest_error" and failure.document_version_id is None:
            problems.append(f"{name}: names no document version")
        if code in _RECONCILE_FAILURES and failure.decision_id is None:
            problems.append(f"{name}: a reconcile failure names its decision")
        if code in _NO_CALL_FAILURES:
            if failure.call_id is not None:
                problems.append(f"{name}: a hard validation failure has no validated call")
        elif failure.scope == "candidate":
            call = context.calls.get(failure.call_id) if failure.call_id else None
            if call is None or call.candidate_id != failure.candidate_id:
                problems.append(f"{name}: names the validated call of its candidate")
        if failure.decision_id is not None and failure.decision_id not in context.decisions:
            problems.append(f"{name}: unknown decision")
        related = context.results.get(failure.related_result_id) if failure.related_result_id else None
        if failure.related_result_id is not None and related is None:
            problems.append(f"{name}: unknown related result")
        if failure.evidence_retained:
            if related is None or failure.call_id not in related.lineage.contributing_call_ids:
                problems.append(f"{name}: retained evidence must stay in its related result")
        if failure.evidence_retained != bool(failure.call_id and failure.call_id in context.call_results):
            problems.append(f"{name}: evidence retained must say whether its call stays in a result")
        if code in _RECONCILE_FAILURES and related is None:
            problems.append(f"{name}: a reconcile failure names the result it fed")
        if code in _RETAINING_FAILURES and not failure.evidence_retained:
            problems.append(f"{name}: this failure keeps its evidence in a result")
    return problems


def _accounting_problems(results: ResultsFile, context: _Context) -> list[str]:
    """Explicit failures, never silently missing results: every candidate ends as a
    contributor to a result or as a failure row."""
    problems: list[str] = []
    failed = {failure.candidate_id for failure in results.failures if failure.candidate_id}
    contributing = {
        context.calls[call].candidate_id
        for result in results.results
        for call in result.lineage.contributing_call_ids
        if call in context.calls
    }
    validated = {call.candidate_id for call in results.validated_calls}
    for candidate in results.candidates:
        if candidate.candidate_id not in failed and candidate.candidate_id not in contributing:
            problems.append(f"candidate {candidate.candidate_id}: neither in a result nor a failure row")
        if candidate.candidate_id not in validated and candidate.candidate_id not in context.hard_failed:
            problems.append(f"candidate {candidate.candidate_id}: no validated call needs a hard failure row")
    source_rows = [
        failure.candidate_id for failure in results.failures
        if failure.candidate_id and failure.reason_code not in _RECONCILE_FAILURES
    ]
    for repeated in _duplicates(source_rows):
        problems.append(f"candidate {repeated}: has more than one source-stage failure row")
    calls_held = [call for result in results.results for call in result.lineage.contributing_call_ids]
    for repeated in _duplicates(calls_held):
        problems.append(f"call {repeated}: contributes to more than one result")
    return problems


def _qualifier_locator_problems(
    qualifier: ValidatedQualifier, document: DocumentVersion | None, name: str,
) -> list[str]:
    chunk, span, page = qualifier.chunk, qualifier.char_span, qualifier.physical_page
    status = qualifier.verification_status
    cited = qualifier.candidate_cited_pages
    problems = []
    if qualifier.evidence_origin == "markdown":
        if status not in (None, "text_verified") or cited:
            problems.append(f"{name}: Markdown qualifier only supports text verification")
        if (chunk.kind != "text_chars" or chunk.pages or page is not None
                or span is None or chunk.char_start is None or chunk.char_end is None
                or not chunk.char_start <= span.start < span.end <= chunk.char_end
                or span.end - span.start != len(qualifier.quote)):
            problems.append(f"{name}: Markdown qualifier needs a literal span inside its current text chunk")
        return problems

    if (chunk.kind == "text_chars" or not chunk.pages or chunk.char_start is not None or chunk.char_end is not None):
        problems.append(f"{name}: PDF qualifier needs a presented PDF chunk inside its source")
    elif document is not None:
        last_page = max(chunk.pages) if status is not None else page
        if last_page is not None and (document.pdf_page_count is None or last_page > document.pdf_page_count):
            problems.append(f"{name}: PDF qualifier needs a presented PDF chunk inside its source")
    if status in ("not_verified", "not_independently_checked"):
        if page is not None or span is not None:
            problems.append(f"{name}: unverified qualifier cannot carry a verified locator")
    elif page not in chunk.pages or span is not None:
        problems.append(f"{name}: verified PDF qualifier needs a physical page inside its presented PDF chunk")
    if not set(cited) <= set(chunk.pages):
        problems.append(f"{name}: candidate-cited pages must be inside the qualifier's presented PDF chunk")
    return problems


def _qualifier_problems(results: ResultsFile, context: _Context) -> list[str]:
    """Check source locations, lineage placement and coverage of qualifiers."""
    problems = []
    registry = set(results.validated_qualifiers)
    if len(registry) != len(results.validated_qualifiers):
        problems.append("validated qualifiers: duplicate registry entry")
    for qualifier in results.validated_qualifiers:
        name = f"qualifier in {qualifier.document_version_id}/{qualifier.chunk.chunk_id}"
        document = context.documents.get(qualifier.document_version_id)
        if document is None:
            problems.append(f"{name}: unknown document version")
        if not qualifier.kind.strip() or not qualifier.quote.strip():
            problems.append(f"{name}: requires nonempty kind and quote")
        problems += _qualifier_locator_problems(qualifier, document, name)
        candidate = context.candidates.get(qualifier.target_candidate_id)
        if qualifier.target_candidate_id is not None:
            proposal = QualifierProposal(qualifier.kind, qualifier.quote)
            if (candidate is None or not _qualifier_matches(qualifier, candidate)
                    or candidate.chunk != qualifier.chunk or proposal not in candidate.qualifiers):
                problems.append(f"{name}: direct qualifier must match its extracted candidate and proposal")
        if qualifier.candidate_cited_pages:
            cited = set(qualifier.candidate_cited_pages)
            if (candidate is None
                    or qualifier.candidate_cited_pages != tuple(page for page in candidate.cited_pages if page in cited)):
                problems.append(f"{name}: candidate-cited pages must follow the direct target's citation order")

    accounted = set()
    rejected = set()
    for failure in results.failures:
        name = f"failure {failure.failure_id}"
        code = failure.reason_code
        proposal = failure.rejected_qualifier
        if (proposal is not None) != (code == "qualifier_quote_not_found"):
            problems.append(f"{name}: rejected qualifier belongs on a qualifier_quote_not_found failure")
        if proposal is not None:
            rejected.add((failure.document_version_id, failure.chunk_id, failure.sub_asset_class,
                          failure.view, proposal))
        if code == "qualifier_unattached" and not failure.qualifiers:
            problems.append(f"{name}: unattached qualifier failure needs a validated qualifier")
        if len(set(failure.qualifiers)) != len(failure.qualifiers):
            problems.append(f"{name}: repeated qualifier")
        match_ids = {failure.candidate_id}
        decision = context.decisions.get(failure.decision_id)
        if decision is not None and code == "superseded_by_reconcile":
            for member in decision.members:
                if member.role == "superseded" and member.primary_call_id == failure.call_id:
                    match_ids.update(context.calls[cid].candidate_id for cid in member.call_ids if cid in context.calls)
        for qualifier in failure.qualifiers:
            if qualifier not in registry:
                problems.append(f"{name}: qualifier is absent from the validated registry")
            if code in _RETAINING_FAILURES | {"duplicate_same_view", "qualifier_quote_not_found"}:
                problems.append(f"{name}: a duplicate, merge or rejected quote cannot account for a validated qualifier")
                continue
            if code == "qualifier_unattached":
                linked = ((failure.document_version_id, failure.chunk_id, failure.sub_asset_class, failure.view)
                          == (qualifier.document_version_id, qualifier.chunk.chunk_id, qualifier.sub_asset_class, qualifier.view))
            else:
                linked = any(_qualifier_matches(qualifier, context.candidates[cid]) for cid in match_ids
                             if cid in context.candidates)
            if not linked:
                problems.append(f"{name}: qualifier does not match the failed stance lineage")
                continue
            accounted.add(qualifier)

    by_stance = {}
    for qualifier in registry:
        key = (qualifier.document_version_id, qualifier.sub_asset_class, qualifier.view)
        by_stance.setdefault(key, set()).add(qualifier)
    for result in results.results:
        name = f"result {result.result_id}"
        primary = context.calls.get(result.lineage.primary_call_id)
        candidate = context.candidates.get(primary.candidate_id) if primary else None
        if candidate is not None and (result.scope, result.horizon) != (candidate.scope, candidate.horizon):
            problems.append(f"{name}: scope and horizon must match the primary candidate")
        attached = set(result.qualifiers)
        if len(attached) != len(result.qualifiers):
            problems.append(f"{name}: repeated qualifier")
        contributing = result.lineage.contributing_call_ids
        eligible = _qualifiers_for_calls(contributing, by_stance, context)
        carried = set()
        if attached - eligible:
            displaced = set(result.lineage.displaced_call_ids)
            same_view_losers = (
                call_id
                for did in result.lineage.decision_ids if did in context.decisions
                for member in same_view_superseded_members(context.decisions[did], result.view, contributing)
                for call_id in member.call_ids if call_id in displaced
            )
            carried = {q for q in _qualifiers_for_calls(same_view_losers, by_stance, context) if q.view == result.view}
        if attached - eligible - carried:
            problems.append(f"{name}: qualifier is unregistered or does not match its retained stance lineage")
        if eligible - attached:
            problems.append(f"{name}: validated qualifier missing from a matching retained stance")
        accounted.update(attached & (eligible | carried))

    validated_proposals = {(q.target_candidate_id, QualifierProposal(q.kind, q.quote)) for q in registry}
    for candidate in results.candidates:
        for proposal in candidate.qualifiers:
            key = (candidate.document_version_id, candidate.chunk.chunk_id, candidate.sub_asset_class, candidate.view, proposal)
            if (candidate.candidate_id, proposal) not in validated_proposals and key not in rejected:
                problems.append(f"candidate {candidate.candidate_id}: qualifier proposal has no validation outcome")
    for qualifier in results.validated_qualifiers:
        if qualifier not in accounted:
            problems.append(
                f"validated qualifier in {qualifier.document_version_id}/{qualifier.chunk.chunk_id} "
                "is missing from every final result and failure row"
            )

    for decision in results.decisions:
        if decision.kind != "reconcile_exact_distinct":
            continue
        for result in results.results:
            held = set(result.lineage.contributing_call_ids)
            membership = sum(bool(held.intersection(member.call_ids)) for member in decision.members)
            if membership > 1:
                problems.append(f"result {result.result_id}: exact reconciliation kept these stances distinct")
            if membership and decision.decision_id not in result.lineage.decision_ids:
                problems.append(f"result {result.result_id}: missing exact distinct decision in lineage")
    return problems


def _qualifiers_for_calls(call_ids, by_stance, context: _Context) -> set[ValidatedQualifier]:
    qualifiers = set()
    for call_id in call_ids:
        call = context.calls.get(call_id)
        candidate = context.candidates.get(call.candidate_id) if call else None
        if candidate is not None:
            key = (candidate.document_version_id, candidate.sub_asset_class, candidate.view)
            qualifiers.update(q for q in by_stance.get(key, ()) if _qualifier_matches(q, candidate))
    return qualifiers


def _qualifier_matches(qualifier: ValidatedQualifier, candidate: Candidate) -> bool:
    return ((qualifier.document_version_id, qualifier.sub_asset_class, qualifier.view)
            == (candidate.document_version_id, candidate.sub_asset_class, candidate.view)
            and qualifier.target_candidate_id in (None, candidate.candidate_id))


# --------------------------------------------------------------------------- #
# Ordering and grouping. Any review organization derives from the same records.
# --------------------------------------------------------------------------- #


def decision_target(results: ResultsFile, result: AuthoritativeResult) -> DecisionTarget:
    """The reference an analyst decision stores for one result in this file."""
    if result not in results.results:
        raise ResultsValidationError(["decision target: result must belong to the results file"])
    return DecisionTarget(results.batch.batch_id, result.result_id, result.result_version)


# Display labels. People see these; records and references hold full identifiers. A label
# is never stored, compared or used as a key, because it can change between runs.
VIEW_WORDS = {"O": "Overweight", "N": "Neutral", "U": "Underweight", "UNCERTAIN": "Uncertain"}


def document_label(document: DocumentVersion) -> str:
    return f"{document.firm} / {document.title}"


def result_labels(results: ResultsFile) -> dict[str, str]:
    """Each result id's readable label, `Firm / Leaf / View`. Rows that would read alike,
    such as open rows sharing one view, are numbered in row order."""
    bases = {
        result.result_id: f"{result.firm} / {result.sub_asset_class} / {VIEW_WORDS[result.view]}"
        for result in results.results
    }
    totals = Counter(bases.values())
    seen: Counter = Counter()
    labels: dict[str, str] = {}
    for result in results_by_call(results):
        base = bases[result.result_id]
        seen[base] += 1
        labels[result.result_id] = base if totals[base] == 1 else f"{base} ({seen[base]} of {totals[base]})"
    return labels


def results_by_firm(results: ResultsFile) -> list[AuthoritativeResult]:
    """Firm order by normalized key, then today's row order within a firm."""
    return sorted(results.results, key=lambda result: (result.firm_key, result.output_ordinal))


def results_by_document(results: ResultsFile) -> dict[str, list[AuthoritativeResult]]:
    """Each document version's results, in row order: every result that keeps one of
    its passages. A merged result appears under each document it draws on."""
    passages = {passage.passage_id: passage for passage in results.passages}
    grouped: dict[str, list[AuthoritativeResult]] = {
        document.document_version_id: [] for document in results.documents
    }
    for result in sorted(results.results, key=lambda item: item.output_ordinal):
        seen: set[str] = set()
        for item in result.passage_ids:
            document = passages[item].document_version_id
            if document not in seen:
                seen.add(document)
                grouped[document].append(result)
    return grouped


def results_by_call(results: ResultsFile) -> list[AuthoritativeResult]:
    """Today's row order: the order calls appear in the output files."""
    return sorted(results.results, key=lambda result: result.output_ordinal)

