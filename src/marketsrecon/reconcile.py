"""Post-run firm-reconcile stage (the client's own two-pass design).

`reconcile.py` consumes one or more frozen run `output.csv` files (in practice
the single combined 98-batch output) and writes a RECONCILED master plus a
dual-confidence audit trail. It SUPERSEDES `src/crosscheck.py` as the acting
stage - crosscheck stays untouched as a bare report tool. The join normalization
is imported from `marketsrecon.normalize` (never reimplemented), exactly as crosscheck does, so
"same firm + same leaf" means one thing everywhere.

    .venv/bin/python -m marketsrecon.reconcile \\
        --outputs <output.csv ...> --out-dir <dir> \\
        [--engine claude --model opus --effort medium]

Group calls by normalized firm and taxonomy leaf. Same-view rows merge
deterministically. Different views follow the client's conflict rule with no
model: the strictly newest document decides when every row is dated, two rows
give UNCERTAIN, and three or more give the most common view (a tie gives
UNCERTAIN). Each outcome is one flagged row that keeps the evidence of the rows
it retains; rows dropped by recency stay in lineage and the failures file. The
optional near-leaf pass compares related taxonomy leaves before the final
uniqueness check.
"""

from __future__ import annotations

import argparse
import csv
import functools
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, TYPE_CHECKING

from marketsrecon.engine_settings import extract_json, resolve_model
from marketsrecon import llm, provenance
from marketsrecon.recording import RecordingContext, RecordingError, require_context
from marketsrecon.assemble import (
    CLIENT_FAILURE_COLUMNS,
    FAILURE_COLUMNS,
    OUTPUT_COLUMNS,
    client_failure_label,
    stance_identity,
)
from marketsrecon.commentary import Commentary, append_note, commentary_from_row, merge_commentaries, row_columns
from marketsrecon.csvio import write_csv
# Reuse the ground-truth join normalization (imported, never reimplemented) so a
# reconcile key is identical to the eval harness's and to crosscheck's. The
# leaf-token helpers back the deterministic near-leaf candidate lanes (Phase 3).
from marketsrecon.normalize import leaf_key, leaf_tokens, normalize_firm, token_overlap
from marketsrecon.taxonomy import Taxonomy, UnknownTaxonomyLabel, load_taxonomy

if TYPE_CHECKING:
    from marketsrecon.results import CallId, Decision, Failure, ValidatedQualifier
    from marketsrecon.source_records import SourceRecords

from marketsrecon.resources import PROMPTS_DIR
RECONCILE_SCOPE_PROMPT = PROMPTS_DIR / "reconcile_scope.md"
RECONCILE_NEARLEAF_PROMPT = PROMPTS_DIR / "reconcile_nearleaf.md"

# Historical scope-gate categorical verdicts, kept for replay of saved runs. The
# model returns only the first two; the third is the code-only fail-closed
# sentinel (engine failure / bad verdict).
VERDICT_SAME_CLAIM = "same_claim"
VERDICT_DISTINCT = "distinct_claims"
VERDICT_NEEDS_HUMAN = "needs_human"
VALID_SCOPE_VERDICTS = frozenset({VERDICT_SAME_CLAIM, VERDICT_DISTINCT})

# The exact-leaf conflict rule is documented under "Resolution and
# conflicting views" in docs/RESULTS_CONTRACT.md. Changes to these defaults
# require a recorded owner decision.
TIE_VIEW = "UNCERTAIN"  # a tie for most common view
UNCERTAIN_COUNTS_AS_VOTE = True  # UNCERTAIN rows count toward the most common view
RECENCY_REQUIRES_EVERY_DATE = True  # one undated row blocks the recency step

# Rule names recorded on conflict decisions. A `recency_` prefix means the
# newest document's rows went on to the count rule.
RULE_RECENCY = "recency"
RULE_MAJORITY = "majority_view"
RULE_TWO_ROWS = "two_row_conflict"
RULE_TIE = "majority_tie"
RECENCY_PREFIX = "recency_"

# Per-row reconcile actions (audit `action` column).
ACTION_MERGED = "merged"
ACTION_KEPT_DISTINCT = "kept_distinct"
ACTION_SUPERSEDED = "superseded"
ACTION_WINNER = "winner"
ACTION_NEEDS_HUMAN = "needs_human"

# New failure reason codes emitted here (registered in marketsrecon.assemble
# ALL_REASON_CODES / CLIENT_FAILURE_LABELS).
REASON_MERGED = "merged_by_reconcile"
REASON_SUPERSEDED = "superseded_by_reconcile"
REASON_CONSOLIDATED = "conflicting_views_consolidated"

# Phase 3 near-leaf reason codes (also registered in marketsrecon.assemble).
REASON_NEAR_LEAF_MERGED = "near_leaf_merged"
REASON_NEAR_LEAF_SUPERSEDED = "near_leaf_superseded"

# --- Near-leaf candidate generation (deterministic, three bounded lanes) ------ #
LANE_STRUCTURAL = "structural"
LANE_SHORT_LABEL = "short_label_containment"
LANE_SIBLING_CATEGORY = "sibling_category"
STRUCTURAL_MIN_OVERLAP = 0.50
SHORT_LABEL_MAX_TOKENS = 2
# Locked categories whose leaves describe one dimension in vocabularies the
# token lanes cannot bridge ("Duration - Long" vs "Long-Dated Bonds"). Two of
# their leaves pair only when the firm has a row on each from the same source
# with the same view. The judge still decides every merge.
SIBLING_CATEGORIES = frozenset({"Fixed Income - Duration"})

# Near-leaf grouping relationships the model may return.
NL_SAME_CLAIM = "same_claim"
NL_DISTINCT = "distinct"
VALID_NL_RELATIONSHIPS = frozenset({NL_SAME_CLAIM, NL_DISTINCT})

# Near-leaf per-row audit actions.
NL_ACTION_WINNER = "winner"
NL_ACTION_MERGED = "merged"
NL_ACTION_SUPERSEDED = "superseded"
NL_ACTION_KEPT = "kept"
NL_ACTION_NEEDS_HUMAN = "needs_human"

# Deterministic precedence rankings (higher wins). basis: stated beats implied,
# the existing stated-beats-implied convention.
_BAND_RANK = {"Low": 0, "Medium": 1, "High": 2}
_BASIS_RANK = {"inferred": 0, "forecast_delta": 1, "stated": 2}

Runner = Callable[[list[str], str], object]


class ReconcileError(RuntimeError):
    """A fatal problem loading the run outputs."""


# --------------------------------------------------------------------------- #
# Row loading (full output rows - reconcile rewrites whole rows, not a subset)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class Row:
    raw: dict[str, str]
    firm: str
    firm_key: str
    leaf: str
    view: str
    date: str
    source_title: str
    url: str
    commentary: str
    confidence: int | None
    band: str
    review_flag: str
    basis: str
    checker_strength: str
    call_language: str
    quote_match: str
    source_file: str
    index: int
    structured_date: tuple[int, int, int] | None = None
    has_structured_date: bool = False
    structured_origin: str | None = None
    structured_commentary: Commentary | None = None
    structured_documents: tuple[str, ...] | None = None
    scope: str | None = None
    horizon: str | None = None
    distinct_decisions: frozenset[str] = frozenset()
    evidence_spans: tuple[str, ...] = ()
    qualifiers: tuple[ValidatedQualifier, ...] = ()


_REQUIRED_COLUMNS = frozenset({"Firm", "Sub-Asset Class", "View"})


def load_rows(paths: list[Path]) -> list[Row]:
    rows: list[Row] = []
    for path in paths:
        rows.extend(_read_rows(path))
    return rows


def _read_rows(path: Path) -> list[Row]:
    if not path.is_file():
        raise ReconcileError(f"output not found: {path}")
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            raise ReconcileError(f"CSV is empty: {path}")
        missing = _REQUIRED_COLUMNS - set(reader.fieldnames)
        if missing:
            raise ReconcileError(
                f"{path} missing required columns: {', '.join(sorted(missing))}"
            )
        tag = str(path)
        return [row_from_raw(raw, tag, index) for index, raw in enumerate(reader)]


def row_from_raw(raw: dict[str, str], source_file: str, index: int) -> Row:
    """Build a Row from a raw output-CSV dict. Shared by file loading and by the
    near-leaf pass, which re-parses the exact-reconciled output dicts."""
    firm = (raw.get("Firm") or "").strip()
    return Row(
        raw=dict(raw),
        firm=firm,
        firm_key=normalize_firm(firm),
        leaf=leaf_key(raw.get("Sub-Asset Class") or ""),
        view=(raw.get("View") or "").strip(),
        date=(raw.get("Date") or "").strip(),
        source_title=(raw.get("Source") or "").strip(),
        url=(raw.get("URL") or "").strip(),
        commentary=(raw.get("Full Commentary") or "").strip(),
        confidence=_parse_int(raw.get("confidence")),
        band=(raw.get("band") or "").strip(),
        review_flag=(raw.get("review_flag") or "").strip(),
        basis=(raw.get("basis") or "").strip(),
        checker_strength=(raw.get("checker_strength") or "").strip(),
        call_language=(raw.get("call_language") or "").strip(),
        quote_match=(raw.get("quote_match") or "").strip(),
        source_file=source_file,
        index=index,
    )


def _parse_int(value: str | None) -> int | None:
    try:
        return int((value or "").strip())
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# Grouping
# --------------------------------------------------------------------------- #


def group_rows(rows: list[Row]) -> dict[tuple[str, str], list[Row]]:
    """Group on (firm_key, leaf), preserving input order within each key."""
    groups: dict[tuple[str, str], list[Row]] = {}
    for row in rows:
        groups.setdefault((row.firm_key, row.leaf), []).append(row)
    return groups


def multi_row_keys(groups: dict[tuple[str, str], list[Row]]) -> list[tuple[str, str]]:
    """Multi-row keys in deterministic (firm_key, leaf) order - the scope-gate
    batch order, so a group's position (its group_id) is stable across runs."""
    return sorted(k for k, members in groups.items() if len(members) >= 2)


# --------------------------------------------------------------------------- #
# Scope gate (LLM, categorical, batched)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class Verdict:
    verdict: str
    reason: str
    model_record: object | None = field(default=None, metadata={"record": False})


def _model_record(result):
    """Reference the successful recorded attempt without storing machine paths."""
    from marketsrecon.results import ModelRecordRef
    if not result.record_paths:
        return None
    try:
        record = json.loads(result.record_paths[-1].read_text(encoding="utf-8"))
        return ModelRecordRef(record["call_id"], record["attempt"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise RecordingError("could not read the recorded reconciliation attempt") from exc


_SCOPE_FAILED_REASON = "scope gate failed; degraded to needs_human"
_NO_LLM_REASON = "LLM scope gate skipped (--no-llm); degraded to needs_human"


def parse_reconcile_scope(raw_response: str) -> dict[int, Verdict]:
    """Parse the scope verdicts used in historical recorded reconciliation."""
    allowed = VALID_SCOPE_VERDICTS
    payload = json.loads(extract_json(raw_response))
    if not isinstance(payload, dict):
        raise ValueError("reconcile scope response must be a JSON object")
    groups_raw = payload.get("groups")
    if not isinstance(groups_raw, list):
        raise ValueError("reconcile scope response must include a groups list")
    verdicts: dict[int, Verdict] = {}
    for item in groups_raw:
        if not isinstance(item, dict):
            raise ValueError("each group must be a JSON object")
        group_id = item.get("group_id")
        if not isinstance(group_id, int) or isinstance(group_id, bool):
            raise ValueError("each group needs an integer group_id")
        verdict = item.get("verdict")
        if verdict not in allowed:
            raise ValueError(
                f"verdict must be one of {', '.join(sorted(allowed))}; got {verdict!r}"
            )
        if group_id in verdicts:
            raise ValueError("each group_id must occur once")
        reason = item.get("reason", "")
        if not isinstance(reason, str):
            raise ValueError("group reason must be a string")
        verdicts[group_id] = Verdict(verdict=verdict, reason=reason.strip())
    return verdicts


def recorded_scope_verdicts(groups: list[list[Row]], **options) -> dict[int, Verdict]:
    """Historical same-claim judgments, retained for replay of saved attempts."""
    return scope_verdicts(groups, **options)


def scope_verdicts(
    groups: list[list[Row]],
    *,
    engine: str,
    model: str | None,
    effort: str | None,
    runner: Runner | None = None,
    context: RecordingContext | None = None,
    use_llm: bool = True,
) -> dict[int, Verdict]:
    """The historical scope gate: one same-claim or distinct-claims verdict per
    multi-row group. Only the recorded-replay path (`_recorded_scope`) calls it;
    current reconciliation applies the client's conflict rule without a model."""
    fallback = VERDICT_NEEDS_HUMAN
    if not groups:
        return {}
    if not use_llm:
        return {i: Verdict(fallback, _NO_LLM_REASON) for i in range(len(groups))}

    def row_input(row: Row) -> dict:
        return {
            "view": row.view, "source_title": row.source_title, "date": row.date,
            "full_commentary": row.commentary,
            **({"scope": row.scope} if row.scope else {}),
            **({"horizon": row.horizon} if row.horizon else {}),
        }

    context = require_context(context).for_stage("reconcile_scope", source_id=None, chunk_id=None)
    inputs = {
        "groups": [
            {
                "group_id": i,
                "firm": members[0].firm,
                "sub_asset_leaf": members[0].leaf,
                "rows": [row_input(row) for row in members],
            }
            for i, members in enumerate(groups)
        ]
    }
    failed = Verdict(fallback, _SCOPE_FAILED_REASON)
    try:
        result = llm.call_parsed(
            RECONCILE_SCOPE_PROMPT,
            inputs,
            engine=engine,
            model=model,
            effort=effort,
            runner=runner,
            parser=parse_reconcile_scope, context=context,
        )
    except RecordingError:
        raise
    except Exception:  # noqa: BLE001 - model or parsing failure leaves a judgment open
        return {i: failed for i in range(len(groups))}

    payload: dict[int, Verdict] = result.payload
    reference = _model_record(result)
    return {i: replace(payload.get(i, failed), model_record=reference)
            for i in range(len(groups))}


# --------------------------------------------------------------------------- #
# Deterministic merge + precedence
# --------------------------------------------------------------------------- #


def _pipe_join_dedupe(cells: list[str]) -> str:
    """Split each cell on `|`, drop blanks, dedupe exact members preserving input
    order, and re-join. Used for Source / URL / Date across merged members (a
    member cell may itself already be pipe-joined for a grouped row)."""
    seen: set[str] = set()
    out: list[str] = []
    for cell in cells:
        for part in (cell or "").split("|"):
            part = part.strip()
            if not part or part in seen:
                continue
            seen.add(part)
            out.append(part)
    return " | ".join(out)


def _or_review_flags(flags: list[str]) -> str:
    """OR review flags across members: any strong_review wins, then any review."""
    values = set(flags)
    if "strong_review" in values:
        return "strong_review"
    if "review" in values:
        return "review"
    return "none"


def _merged_commentary_columns(ordered: list[Row]) -> dict[str, str]:
    """The structured commentary columns (+ rendered Full Commentary) for a
    merged row: every member's segments, primary first, each labeled by its
    source title; reviewer notes joined. Members' structured columns are used
    when present and parsed from Full Commentary for legacy rows."""
    columns = row_columns(merge_commentaries([
        r.structured_commentary if r.structured_commentary is not None else commentary_from_row(r.raw)
        for r in ordered]))
    if all(row.structured_origin is not None for row in ordered):
        from marketsrecon.results import derive_row_origin
        origins = [origin for row in ordered for origin in (
            ("markdown", "pdf") if row.structured_origin == "both" else (row.structured_origin,))]
        columns["evidence_origin"] = derive_row_origin(origins)
    return columns


def merge_same_view(members: list[Row]) -> tuple[dict[str, str], Row, list[Row]]:
    """Merge same-claim, same-view members into ONE surviving row.

    Returns (merged_row, winner, losers). The winner (max confidence, input order
    breaks ties) supplies the deterministic per-member columns (basis,
    checker_strength, call_language, quote_match, band); Source/URL/Date are
    pipe-joined across all members; commentary is labeled and `||||`-merged in
    every structured column, winner first; confidence is the max; review_flag is
    the OR."""
    winner = max(members, key=lambda r: (r.confidence or 0))
    merged = _merge_rows(members, winner)
    merged["confidence"] = str(max((r.confidence or 0) for r in members))
    merged["band"] = winner.band
    return merged, winner, [r for r in members if r is not winner]


def _merge_rows(members: list[Row], primary: Row) -> dict[str, str]:
    merged = dict(primary.raw)
    merged["Source"] = _pipe_join_dedupe([r.source_title for r in members])
    merged["URL"] = _pipe_join_dedupe([r.url for r in members])
    merged["Date"] = _pipe_join_dedupe([r.date for r in members])
    merged.update(_merged_commentary_columns([primary, *[r for r in members if r is not primary]]))
    merged["review_flag"] = _or_review_flags([r.review_flag for r in members])
    return merged


def _fmt_date(parts: tuple[int, int, int]) -> str:
    year, month, day = parts
    return f"{day:02d}/{month:02d}/{year}"


def _row_date(cell: str) -> tuple[int, int, int] | None:
    """The newest DD/MM/YYYY date in a (possibly pipe-joined) Date cell, as a
    (year, month, day) tuple for comparison; None when the cell has none."""
    found = [
        (int(m.group(3)), int(m.group(2)), int(m.group(1)))
        for m in re.finditer(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b", cell or "")
    ]
    return max(found) if found else None


def resolve_conflict(members: list[Row]) -> tuple[Row | None, str, str]:
    """Deterministic precedence ladder for same-claim, conflicting-view members.

    Applies recency → basis → confidence band/number in order; the FIRST rule
    that yields a UNIQUE winner ends it. Returns (winner|None, rule, detail);
    None winner means rule 4 (needs_human): keep every row.
    """
    # Rule 1 - recency (only when EVERY row is dated and one date is strictly newest).
    dated = [(row, row.structured_date if row.has_structured_date else _row_date(row.date)) for row in members]
    if all(parts is not None for _, parts in dated):
        newest = max(parts for _, parts in dated)  # type: ignore[type-var]
        winners = [row for row, parts in dated if parts == newest]
        if len(winners) == 1:
            return winners[0], "recency", f"newest date {_fmt_date(newest)}"

    # Rule 2 - basis (stated > forecast_delta > inferred).
    ranked = [(row, _BASIS_RANK.get(row.basis, -1)) for row in members]
    top_basis = max(rank for _, rank in ranked)
    basis_winners = [row for row, rank in ranked if rank == top_basis]
    if len(basis_winners) == 1:
        winner = basis_winners[0]
        return winner, "basis", f"basis '{winner.basis}' beats the other rows"

    # Rule 3 - confidence band, then numeric confidence.
    def band_conf(row: Row) -> tuple[int, int]:
        return (_BAND_RANK.get(row.band, -1), row.confidence or 0)

    best = max(band_conf(row) for row in members)
    conf_winners = [row for row in members if band_conf(row) == best]
    if len(conf_winners) == 1:
        winner = conf_winners[0]
        return winner, "confidence", f"band {winner.band or '-'} / confidence {winner.confidence}"

    # Rule 4 - no unique winner: escalate the whole group to a human.
    return None, "needs_human", "no deterministic rule produced a unique winner"


# --------------------------------------------------------------------------- #
# The client's conflict rule (current exact pass; no model)
# --------------------------------------------------------------------------- #


_VIEW_ORDER = {"O": 0, "N": 1, "U": 2, "UNCERTAIN": 3}


def _row_documents(row: Row) -> tuple[str, ...]:
    """The source documents a row comes from. Structured rows name their
    document versions (a whole analyst group for grouped sources); legacy rows
    fall back to the displayed source and URL."""
    if row.structured_documents is not None:
        return tuple(sorted(set(row.structured_documents)))
    return (row.source_title, row.url)


def _row_newest_date(row: Row) -> tuple[int, int, int] | None:
    return row.structured_date if row.has_structured_date else _row_date(row.date)


def newest_document_rows(members: list[Row]) -> list[Row] | None:
    """The rows of the strictly newest document, or None when recency does not
    apply: a row is undated, the rows share one document, or two documents tie."""
    dated = [(row, _row_newest_date(row)) for row in members]
    if any(date is None for _, date in dated):
        if RECENCY_REQUIRES_EVERY_DATE:
            return None
        dated = [(row, date) for row, date in dated if date is not None]
    if not dated or len({_row_documents(row) for row in members}) < 2:
        return None
    newest = max(date for _, date in dated)  # type: ignore[type-var]
    kept = [row for row, date in dated if date == newest]
    return kept if len({_row_documents(row) for row in kept}) == 1 else None


def view_counts(rows: list[Row]) -> list[tuple[str, int]]:
    """Votes per view, most common first, in O, N, U, UNCERTAIN order on ties."""
    votes = Counter(row.view for row in rows if UNCERTAIN_COUNTS_AS_VOTE or row.view != "UNCERTAIN")
    return sorted(votes.items(), key=lambda item: (-item[1], _VIEW_ORDER.get(item[0], len(_VIEW_ORDER)), item[0]))


def count_rule(rows: list[Row]) -> tuple[str, str]:
    """(view, rule) for rows whose views differ: two rows give UNCERTAIN; three
    or more give the most common view, and a tie gives TIE_VIEW."""
    if len(rows) == 2:
        return "UNCERTAIN", RULE_TWO_ROWS
    ranked = view_counts(rows)
    if not ranked or (len(ranked) > 1 and ranked[0][1] == ranked[1][1]):
        return TIE_VIEW, RULE_TIE
    return ranked[0][0], RULE_MAJORITY


def conflict_rule(members: list[Row]) -> tuple[list[Row], list[Row], str, str]:
    """Apply the client's rule to rows whose views differ.

    Returns (kept, dropped, view, rule). Recency keeps only the strictly newest
    document's rows; the count rule then applies unless they share one view.
    Confidence and basis never take part."""
    newest = newest_document_rows(members)
    if newest is None:
        view, rule = count_rule(members)
        return list(members), [], view, rule
    kept_ids = {id(row) for row in newest}
    dropped = [row for row in members if id(row) not in kept_ids]
    if len({row.view for row in newest}) == 1:
        return newest, dropped, newest[0].view, RULE_RECENCY
    view, rule = count_rule(newest)
    return newest, dropped, view, RECENCY_PREFIX + rule


def _counts_text(rows: list[Row]) -> str:
    return ", ".join(f"{view} {count}" for view, count in sorted(
        Counter(row.view for row in rows).items(),
        key=lambda item: (_VIEW_ORDER.get(item[0], len(_VIEW_ORDER)), item[0])))


def _date_text(row: Row) -> str:
    date = _row_newest_date(row)
    return _fmt_date(date) if date is not None else "undated"


def _rule_reason(kept: list[Row], dropped: list[Row], view: str, rule: str) -> tuple[str, str]:
    """The decision's one-line reason and its recency detail."""
    detail = ""
    if dropped:
        detail = (f"newest document '{kept[0].source_title}' dated {_date_text(kept[0])}; "
                  f"{len(dropped)} older row(s) dropped")
    base = rule.removeprefix(RECENCY_PREFIX)
    if rule == RULE_RECENCY:
        reason = f"The newest document holds one view, {view}."
    elif base == RULE_TWO_ROWS:
        reason = f"Two rows conflict ({_counts_text(kept)}), so the view is UNCERTAIN."
    elif base == RULE_TIE:
        reason = f"Views tie for most common ({_counts_text(kept)}), so the view is {view}."
    else:
        reason = f"The most common view is {view} ({_counts_text(kept)})."
    return reason, detail


def _rule_note(kept: list[Row], dropped: list[Row], view: str, rule: str) -> str:
    """The reviewer note on the kept row."""
    parts = []
    if dropped:
        parts.append(
            f"Conflicting views: kept only the newest document, '{kept[0].source_title}' "
            f"({_date_text(kept[0])}). Older rows are listed in the failures file: "
            + "; ".join(f"{row.view} in '{row.source_title}' ({_date_text(row)})" for row in dropped) + "."
        )
    base = rule.removeprefix(RECENCY_PREFIX)
    counts = _counts_text(kept)
    if rule == RULE_RECENCY:
        parts.append(f"Its rows share the {view} view. Review recommended.")
    elif base == RULE_TWO_ROWS:
        parts.append(f"Two rows hold conflicting views ({counts}). Marked UNCERTAIN with both rows' evidence. "
                     "Review required.")
    elif base == RULE_TIE:
        parts.append(f"Conflicting views tie for most common ({counts}). Marked {view} with every row's "
                     "evidence. Review required.")
    else:
        parts.append(f"Conflicting views ({counts}). Kept the most common view, {view}, with every row's "
                     "evidence. Review recommended.")
    return " ".join(parts)


# --------------------------------------------------------------------------- #
# Reconcile failures (folded into the run's failure files at the combine step)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class ReconcileFailure:
    reason_code: str
    firm: str
    source: str
    leaf: str
    view: str
    notes: str

    def internal_row(self) -> dict[str, str]:
        """A failures.csv (FAILURE_COLUMNS) row. The internal file carries no Firm
        column, so the firm/source context lives in `message`."""
        return {
            "reason_code": self.reason_code,
            "message": self.notes,
            "source_id": self.source,
            "chunk_id": "",
            "sub_asset_raw": "",
            "sub_asset_class": self.leaf,
            "view": self.view,
            "taxonomy_match": "",
            "evidence_kind": "",
            "evidence_quote": "",
            "locator": "",
            "reasoning": "",
            "basis": "",
            "checker_strength": "",
            "call_language": "",
        }

    def client_row(self) -> dict[str, str]:
        """A failures-client.csv (CLIENT_FAILURE_COLUMNS) row with a plain label."""
        what_happened, explanation = client_failure_label(self.reason_code)
        return {
            "Firm": self.firm,
            "Source": self.source,
            "Sub-Asset Class": self.leaf,
            "View (proposed)": self.view,
            "What happened": what_happened,
            "Explanation": explanation,
            "Evidence / notes": self.notes,
        }


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class KeyDecision:
    """Everything decided for one multi-row key."""

    firm: str
    leaf: str
    members: tuple[Row, ...]
    scope: Verdict
    action_bucket: str
    precedence_rule: str
    emit: dict[int, dict[str, str] | None]  # id(row) -> row to emit, or None to drop
    per_row_action: dict[int, str]  # id(row) -> audit action
    surviving_pointer: str
    failures: tuple[ReconcileFailure, ...]
    rule_detail: str = ""
    subgroup_merges: tuple[KeyDecision, ...] = ()


@dataclass
class ReconcileResult:
    output_rows: list[dict[str, str]]
    audit_rows: list[dict[str, str]]
    failures: list[ReconcileFailure]
    decisions: list[KeyDecision]
    single_row_key_count: int
    multi_row_key_count: int
    same_view_key_count: int  # multi-row keys whose rows all share a view
    conflicting_key_count: int  # multi-row keys with >1 view
    input_row_count: int
    output_row_count: int
    # Populated only when the Phase 3 near-leaf pass runs (--near-leaf); None
    # otherwise, so the exact-only path is byte-identical to before.
    near_leaf: "NearLeafResult | None" = None
    recording_context: RecordingContext | None = None
    stage_provenance: dict | None = None
    results_tracker: object | None = None
    tracked_rows: list | None = None
    projection_taxonomy: Taxonomy | None = None
    source_order: tuple[str, ...] | None = None


def _conflicting_views(members: list[Row]) -> bool:
    # A definite view and UNCERTAIN still differ, even if every definite row agrees.
    return len({row.view for row in members}) > 1


def _decide_key(firm: str, leaf: str, members: list[Row]) -> KeyDecision:
    """One row per firm and leaf: merge a shared view, or apply the client's rule."""
    failures = []
    if not _conflicting_views(members):
        merged, primary, losers = merge_same_view(members)
        kept, dropped, detail = members, [], ""
        action, rule, verdict = "merged", "same_view_merge", Verdict("", "")
        for loser in losers:
            failures.append(ReconcileFailure(
                REASON_MERGED, firm, loser.source_title, leaf, loser.view,
                f"same {loser.view} view on '{leaf}' merged into the kept row from "
                f"{primary.source_title}; wording preserved in the merged commentary",
            ))
    else:
        kept, dropped, view, rule = conflict_rule(members)
        uncertain = rule.removeprefix(RECENCY_PREFIX) in {RULE_TWO_ROWS, RULE_TIE}
        if rule == RULE_RECENCY:
            # The newest document's rows share one view: step 1's merge applies.
            merged, primary, _ = merge_same_view(kept)
        else:
            primary = next((row for row in kept if row.view == view), kept[0])
            merged = _merge_rows(kept, primary)
        merged["View"] = view
        merged["review_flag"] = _or_review_flags(["review", merged["review_flag"]])
        action = "rule_uncertain" if uncertain else "rule_resolved"
        reason, detail = _rule_reason(kept, dropped, view, rule)
        verdict = Verdict("", reason)
        append_note(merged, _rule_note(kept, dropped, view, rule))
        dropped_ids = {id(row) for row in dropped}
        for row in members:
            if row is primary:
                continue
            if id(row) in dropped_ids:
                failures.append(ReconcileFailure(
                    REASON_SUPERSEDED, firm, row.source_title, leaf, row.view,
                    f"{row.view} from '{row.source_title}' ({_date_text(row)}) was dropped: the newest document, "
                    f"'{primary.source_title}' ({_date_text(primary)}), decides '{leaf}' under the recency rule.",
                ))
            else:
                failures.append(ReconcileFailure(
                    REASON_CONSOLIDATED, firm, row.source_title, leaf, row.view,
                    f"{row.view} was consolidated into the {view} row for '{leaf}' with its evidence.",
                ))

    if len({(row.scope, row.horizon) for row in kept}) > 1:
        notes = [
            f"{row.source_title} ({', '.join(part for part in (row.scope, row.horizon) if part)})"
            for row in kept if row.scope or row.horizon
        ]
        append_note(merged, "Scope and horizon by source. " + "; ".join(dict.fromkeys(notes)) + ".")
    dropped_ids = {id(row) for row in dropped}
    return KeyDecision(
        firm, leaf, tuple(members), verdict, action, rule,
        {id(row): merged if row is primary else None for row in members},
        {id(row): ACTION_WINNER if row is primary else ACTION_SUPERSEDED if id(row) in dropped_ids
         else ACTION_MERGED for row in members},
        merged["Source"], tuple(failures), detail,
    )


def _decide_recorded_key(firm: str, leaf: str, members: list[Row], scope: Verdict) -> KeyDecision:
    emit: dict[int, dict[str, str] | None] = {}
    per_row_action: dict[int, str] = {}
    failures: list[ReconcileFailure] = []

    def keep_all(action: str) -> KeyDecision:
        """Keep all rows, flag each for review, and explain why the rows
        remain visible."""
        for row in members:
            out = dict(row.raw)
            if (row.review_flag or "none") == "none":
                out["review_flag"] = "review"
            others = "; ".join(
                f"{m.view} in '{m.source_title}'" + (f" ({m.date})" if m.date else "")
                for m in members
                if m is not row
            )
            why = (
                f"read as distinct claims ({scope.reason}) and no rule picks one; a human should decide"
                if action == ACTION_KEPT_DISTINCT and scope.reason
                else "could not be reconciled automatically; a human should decide"
            )
            append_note(out, f"Also held by this firm: {others} on the same asset; {why}.")
            emit[id(row)] = out
            per_row_action[id(row)] = action
        bucket = "needs_human" if action == ACTION_NEEDS_HUMAN else "distinct"
        rule = "needs_human" if action == ACTION_NEEDS_HUMAN else ""
        return KeyDecision(
            firm, leaf, tuple(members), scope, bucket, rule, emit, per_row_action,
            "(all rows kept)", tuple(failures),
        )

    # Scope-gate degraded: every row survives for a human.
    if scope.verdict == VERDICT_NEEDS_HUMAN:
        return keep_all(ACTION_NEEDS_HUMAN)

    # Distinct claims (client requirement): the deliverable is ONE row per
    # firm and asset, so distinct claims go through the same merge / precedence
    # ladder as a same claim; the surviving row records that the other claim
    # existed and why it was read as distinct, and the losing row is visible in
    # the failures file. Only a ladder with no unique winner keeps both rows.
    distinct = scope.verdict == VERDICT_DISTINCT
    distinct_tag = f" (read as distinct claims: {scope.reason})" if distinct and scope.reason else ""

    views = {row.view for row in members}
    if len(views) == 1:
        identities = {stance_identity(row.scope, row.horizon) for row in members if row.scope or row.horizon}
        identities.discard(("", ""))
        if distinct and len(identities) > 1:
            # Empty identities form their own group, separate from specific scopes.
            groups = defaultdict(list)
            subgroup_merges = []
            for row in members:
                groups[stance_identity(row.scope, row.horizon)].append(row)
            for group in groups.values():
                if len(group) == 1:
                    row = group[0]
                    emit[id(row)] = dict(row.raw)
                    per_row_action[id(row)] = ACTION_KEPT_DISTINCT
                    continue
                merged, winner, losers = merge_same_view(group)
                group_failures = []
                emit[id(winner)] = merged
                per_row_action[id(winner)] = ACTION_WINNER
                for loser in losers:
                    emit[id(loser)] = None
                    per_row_action[id(loser)] = ACTION_MERGED
                    group_failures.append(ReconcileFailure(
                        REASON_MERGED, firm, loser.source_title, leaf, loser.view,
                        f"same {loser.view} view on '{leaf}' merged into the kept row "
                        f"from {winner.source_title}; wording preserved in the merged commentary"
                        + distinct_tag,
                    ))
                failures.extend(group_failures)
                subgroup_merges.append(KeyDecision(
                    firm, leaf, tuple(group), scope, "merged", "same_view_merge",
                    {id(row): merged if row is winner else None for row in group},
                    {id(row): ACTION_WINNER if row is winner else ACTION_MERGED for row in group},
                    merged.get("Source", ""), tuple(group_failures),
                ))
            return KeyDecision(
                firm, leaf, tuple(members), scope, "scope_distinct", "",
                emit, per_row_action, "(distinct identities kept)" if failures else "(all rows kept)",
                tuple(failures), subgroup_merges=tuple(subgroup_merges),
            )
        merged, winner, losers = merge_same_view(members)
        if distinct:
            append_note(
                merged,
                "Also held by this firm: the same view in "
                + "; ".join(f"'{r.source_title}'" + (f" ({r.date})" if r.date else "") for r in losers)
                + f"{distinct_tag}; merged to keep one row per asset.",
            )
        emit[id(winner)] = merged
        per_row_action[id(winner)] = ACTION_WINNER
        for loser in losers:
            emit[id(loser)] = None
            per_row_action[id(loser)] = ACTION_MERGED
            failures.append(
                ReconcileFailure(
                    REASON_MERGED, firm, loser.source_title, leaf, loser.view,
                    f"same {loser.view} view on '{leaf}' merged into the kept row "
                    f"from {winner.source_title}; wording preserved in the merged commentary"
                    + distinct_tag,
                )
            )
        return KeyDecision(
            firm, leaf, tuple(members), scope, "merged", "same_view_merge",
            emit, per_row_action, merged.get("Source", ""), tuple(failures),
        )

    # Conflicting views → precedence ladder (recency → basis → confidence).
    winner, rule, detail = resolve_conflict(members)
    if winner is None:
        return keep_all(ACTION_KEPT_DISTINCT if distinct else ACTION_NEEDS_HUMAN)

    out = dict(winner.raw)
    losers = [m for m in members if m is not winner]
    append_note(
        out,
        "Also held by this firm: "
        + "; ".join(f"{m.view} in '{m.source_title}'" + (f" ({m.date})" if m.date else "") for m in losers)
        + f" on the same asset{distinct_tag}; this row kept by {rule} ({detail}), "
        "the other view is listed in the failures file.",
    )
    if (winner.review_flag or "none") == "none":
        out["review_flag"] = "review"
    emit[id(winner)] = out
    per_row_action[id(winner)] = ACTION_WINNER
    for loser in losers:
        emit[id(loser)] = None
        per_row_action[id(loser)] = ACTION_SUPERSEDED
        failures.append(
            ReconcileFailure(
                REASON_SUPERSEDED, firm, loser.source_title, leaf, loser.view,
                f"{loser.view} superseded by {winner.source_title}'s {winner.view} "
                f"({rule}: {detail}){distinct_tag}",
            )
        )
    return KeyDecision(
        firm, leaf, tuple(members), scope, "superseded", rule,
        emit, per_row_action, winner.source_title, tuple(failures), detail,
    )


AUDIT_COLUMNS = (
    "Firm",
    "Sub-Asset Class",
    "action",
    "scope_verdict",
    "scope_reason",
    "precedence_rule",
    "row_view",
    "row_source",
    "row_date",
    "row_confidence",
    "row_band",
    "row_basis",
    "surviving_row",
)


def _audit_rows(decisions: list[KeyDecision]) -> list[dict[str, str]]:
    """One row per input row that hit a multi-row key, in (firm_key, leaf) then
    member order. Carries BOTH confidences of the client's dual-confidence design:
    the original per-row confidence/band and the reconcile decision."""
    rows: list[dict[str, str]] = []
    for decision in decisions:
        for member in decision.members:
            rows.append(
                {
                    "Firm": member.firm,
                    "Sub-Asset Class": decision.leaf,
                    "action": decision.per_row_action[id(member)],
                    "scope_verdict": decision.scope.verdict,
                    "scope_reason": decision.scope.reason,
                    "precedence_rule": decision.precedence_rule,
                    "row_view": member.view,
                    "row_source": member.source_title,
                    "row_date": member.date,
                    "row_confidence": "" if member.confidence is None else str(member.confidence),
                    "row_band": member.band,
                    "row_basis": member.basis,
                    "surviving_row": decision.surviving_pointer,
                }
            )
    return rows


_GROUP_SELECTION_KINDS = frozenset({
    "assembly_same_view", "assembly_stated_over_implied", "assembly_arbiter", "assembly_unresolved",
})


def _ordered_source_audit(
    sources: list[SourceRecords],
    source_positions: dict[str, int],
    call_positions: dict[CallId, int],
    call_sources: dict[CallId, int],
) -> tuple[tuple[Decision, ...], tuple[Failure, ...]]:
    """Interleave each phase's audit in the order the engine emits it."""
    decisions = {decision.decision_id: decision for source in sources for decision in source.decisions}
    failures = [failure for source in sources for failure in source.failures]
    selection_positions = call_positions.copy()
    for decision in decisions.values():
        if decision.kind in _GROUP_SELECTION_KINDS:
            members = [call_id for member in decision.members for call_id in member.call_ids]
            first = min(call_positions[call_id] for call_id in members)
            selection_positions.update(dict.fromkeys(members, first))

    # The shared-evidence gate groups by the document of each surviving
    # selection, ordered by where that document's first selection appeared.
    shared_calls = [link.primary_call_id for source in sources for link in source.rows]
    shared_calls.extend(failure.call_id for failure in failures
                        if failure.stage == "shared_evidence" and failure.call_id is not None)
    shared_positions = {}
    for call_id in shared_calls:
        position = call_sources[call_id]
        order = selection_positions[call_id]
        shared_positions[position] = min(shared_positions.get(position, order), order)

    def decision_order(decision: Decision) -> tuple[int, int, int]:
        first_call = decision.members[0].primary_call_id
        first_selection = selection_positions[first_call]
        # Group decisions have the group's position even if their first member
        # lists a later winner. Later phases list members in selection order.
        if decision.kind in _GROUP_SELECTION_KINDS:
            return 0, first_selection, 0
        if decision.kind == "assembly_cross_leaf":
            return 1, first_selection, 0
        if decision.stage == "shared_evidence":
            return 2, shared_positions[call_sources[first_call]], first_selection
        if decision.kind == "assembly_sibling_tripwire":
            return 3, first_selection, 0
        raise ReconcileError(f"Unexpected source decision kind: {decision.kind}")

    def failure_order(failure: Failure) -> tuple[int, int]:
        position = source_positions[failure.source_ref]
        if failure.stage == "validation" and failure.scope == "candidate":
            return 0, position
        if failure.stage == "assembly" and failure.scope == "candidate":
            decision = decisions.get(failure.decision_id)
            phase = 2 if decision is not None and decision.kind == "assembly_cross_leaf" else 1
            return phase, selection_positions.get(failure.call_id, position)
        if failure.stage == "shared_evidence":
            return 3, shared_positions[position]
        if failure.stage == "assembly":
            return 4, position
        # The engine appends source and chunk failures after assembly.
        return 5, position

    return tuple(sorted(decisions.values(), key=decision_order)), tuple(sorted(failures, key=failure_order))


def _ordered_source_inputs(
    rows: list[Row], sources: list[SourceRecords], source_order: tuple[str, ...],
) -> tuple[list[Row], list[SourceRecords]]:
    """Interleave verified unit outputs in source processing order."""
    from marketsrecon.source_records import SourceRecords

    positions = {source_id: index for index, source_id in enumerate(source_order)}
    if len(positions) != len(source_order):
        raise ReconcileError("Source order contains duplicate identities")
    documents = sorted(
        (document for source in sources for document in source.documents),
        key=lambda document: positions[document.source_id],
    )
    document_positions = {document.document_version_id: positions[document.source_id] for document in documents}
    candidates = sorted(
        (candidate for source in sources for candidate in source.candidates),
        key=lambda candidate: document_positions[candidate.document_version_id],
    )
    candidate_positions = {candidate.candidate_id: index for index, candidate in enumerate(candidates)}
    calls = sorted(
        (call for source in sources for call in source.validated_calls),
        key=lambda call: candidate_positions[call.candidate_id],
    )
    call_positions = {call.call_id: index for index, call in enumerate(calls)}
    links = [link for source in sources for link in source.rows]
    # Assembly gives each group and leaf the position of its first eligible
    # call. The winner may come from a later companion or displace that call.
    paired = sorted(zip(rows, links, strict=True), key=lambda pair: min(
        call_positions[call_id] for call_id in (
            *pair[1].contributing_call_ids, *pair[1].displaced_call_ids,
        )
    ))
    ordered_rows = [row for row, _ in paired]
    ordered_links = tuple(link for _, link in paired)
    passages = {passage.call_id: passage for source in sources for passage in source.passages}
    audit_order = dict.fromkeys(call_id for link in ordered_links for call_id in link.contributing_call_ids
                                if passages[call_id].page_outcome != "not_checked")
    passage_order = dict.fromkeys((*audit_order, *call_positions))
    call_sources = {
        call.call_id: document_positions[candidates[candidate_positions[call.candidate_id]].document_version_id]
        for call in calls
    }
    decisions, failures = _ordered_source_audit(sources, positions, call_positions, call_sources)
    records = SourceRecords(
        tuple(item for source in sources for item in source.processing),
        tuple(documents), tuple(candidates), tuple(calls), tuple(passages[call_id] for call_id in passage_order),
        decisions, failures, ordered_links,
        tuple(item for source in sources for item in source.validated_qualifiers),
    )
    return ordered_rows, [records]


def run_reconcile(
    paths: list[Path],
    *,
    engine: str = "claude",
    model: str | None = "claude-opus-5-5",
    effort: str | None = "medium",
    runner: Runner | None = None,
    context: RecordingContext | None = None,
    use_llm: bool = True,
    near_leaf: bool = False,
    taxonomy: Taxonomy | None = None,
    qualifier_experiment: bool = False,
    source_order: tuple[str, ...] | None = None,
    _recorded_scope: bool = False,
) -> ReconcileResult:
    """Merge exact-leaf calls, then optionally reconcile related leaves."""
    context = context or RecordingContext(
        "reconcile", Path.cwd() / "reconcile-model-records", "reconcile",
    )
    context = context.for_stage(
        context.stage,
        input_files=tuple(dict.fromkeys((*context.input_files, *paths))),
        upstream_lineage=tuple(dict.fromkeys((*context.upstream_lineage, *(str(p) for p in paths)))),
    )
    captured = provenance.capture_stage(paths)
    input_rows = [_read_rows(path) for path in paths]
    rows = [row for output in input_rows for row in output]
    # The sidecar carries source decisions and call identities without changing
    # the CSV or the model-visible input. Saved legacy outputs have no sidecar.
    from marketsrecon.source_records import parse_source_records
    sidecars = [path.parent / "source_records.json" for path in paths]
    tracker = None
    tracks = None
    for path, sidecar in zip(paths, sidecars, strict=True):
        manifest = path.parent / "manifest.md"
        if (not sidecar.is_file() and manifest.is_file()
                and "- source records: source_records.json" in manifest.read_text(encoding="utf-8").splitlines()):
            raise ReconcileError("source records are missing for a structured source run")
    if qualifier_experiment and not any(path.exists() for path in sidecars):
        raise ReconcileError("qualifier experiment requires source records for all inputs")
    if source_order is not None and (not sidecars or not all(path.is_file() for path in sidecars)):
        raise ReconcileError("source ordering requires source records for all inputs")
    if any(path.exists() for path in sidecars):
        if not all(path.is_file() for path in sidecars):
            raise ReconcileError("source records are missing for one or more inputs")
        from marketsrecon import results as rc
        from marketsrecon.result_producer import Tracker, Tracked, processing_ref
        sources = [parse_source_records(path.read_text(encoding="utf-8")) for path in sidecars]
        if any(len(source.rows) != len(output) for source, output in zip(sources, input_rows, strict=True)):
            raise ReconcileError("source record row count does not match input CSVs")
        if source_order is not None:
            try:
                rows, sources = _ordered_source_inputs(rows, sources, source_order)
            except (KeyError, ValueError) as exc:
                raise ReconcileError("cannot order structured inputs by the source manifest") from exc
        links = [link for source in sources for link in source.rows]
        exact_prompt = RECONCILE_SCOPE_PROMPT.name if _recorded_scope else None
        tracker = Tracker(sources, processing_ref(captured, engine, model, effort, near_leaf, exact_prompt=exact_prompt),
                          qualifier_experiment=qualifier_experiment)
        enriched = []
        for row, link in zip(rows, links, strict=True):
            try:
                call = tracker.calls[link.primary_call_id]
                candidate = tracker.candidates[call.candidate_id]
                document = tracker.documents[candidate.document_version_id]
                document_ids = tracker.document_ids(link.contributing_call_ids)
                dates = [tracker.documents[did].date_iso for did in document_ids]
                if link.group_date_iso is not None:
                    dates.append(link.group_date_iso)
                date = max((tuple(int(part) for part in value.split("-")) for value in dates if value), default=None)
            except (KeyError, ValueError) as exc:
                raise ReconcileError("invalid source record references or dates") from exc
            group_firms = {d.firm_key for d in tracker.documents.values()
                           if document.group_id is not None and d.group_id == document.group_id}
            if ((row.firm_key != document.firm_key and row.firm_key not in group_firms)
                or (row.leaf, row.view, row.confidence, row.band, row.basis) != (
                    candidate.sub_asset_class, candidate.view, call.confidence, call.band, candidate.basis)):
                raise ReconcileError("source record does not match its input row")
            status = rc.derive_review_status(link.review_reasons)
            if row.review_flag != status:
                raise ReconcileError("source record review status does not match its input row")
            from marketsrecon.commentary import Segment
            from marketsrecon.csvio import clean_cell
            passages = [tracker.passages[tracker.calls[cid].passage_id] for cid in link.contributing_call_ids]
            commentary = Commentary(tuple(Segment(clean_cell(p.source_title), clean_cell(p.locator.display),
                clean_cell(p.reasoning), clean_cell(" ... ".join(p.spans)), p.locator.cited_pages, p.evidence_origin,
                p.document_version_id, tracker.documents[p.document_version_id].source_id) for p in passages),
                row.raw.get("Reviewer Notes", ""))
            rendered = row_columns(commentary)
            if any(clean_cell(row.raw.get(name, "")) != clean_cell(rendered[name])
                   for name in ("Reasoning", "Verbatim Evidence", "Locator", "Full Commentary")):
                raise ReconcileError("source record passages do not match their input row")
            origin = rc.derive_row_origin(p.evidence_origin for p in passages)
            if row.raw.get("evidence_origin") != origin:
                raise ReconcileError("source record evidence origin does not match its input row")
            enriched.append(replace(row, review_flag=status, structured_date=date, has_structured_date=True,
                                    structured_origin=origin, structured_commentary=commentary,
                                    structured_documents=document_ids,
                                    scope=candidate.scope, horizon=candidate.horizon,
                                    evidence_spans=tuple(span for p in passages for span in p.spans),
                                    qualifiers=link.qualifiers))
        rows = enriched
        tracks = {id(row): Tracked.source(link) for row, link in zip(rows, links, strict=True)}
    groups = group_rows(rows)
    multi_keys = multi_row_keys(groups)
    conflict_keys = [key for key in multi_keys if _conflicting_views(groups[key])]
    judgments: dict[tuple[str, str], Verdict] = {}
    if _recorded_scope and multi_keys:
        verdicts = recorded_scope_verdicts(
            [groups[key] for key in multi_keys],
            engine=engine, model=model, effort=effort, runner=runner, use_llm=use_llm, context=context,
        )
        judgments = {key: verdicts[i] for i, key in enumerate(multi_keys)}

    decisions: list[KeyDecision] = []
    audit_decisions: list[KeyDecision] = []
    decision_by_key: dict[tuple[str, str], KeyDecision] = {}
    for key in multi_keys:
        members = groups[key]
        firm, leaf = members[0].firm, members[0].leaf
        decision = (_decide_recorded_key(firm, leaf, members, judgments[key]) if _recorded_scope
                    else _decide_key(firm, leaf, members))
        if tracker is not None:
            if decision.subgroup_merges:
                # Record each within-identity merge before the distinct decision,
                # so its winner carries the complete lineage into the latter.
                for merge in decision.subgroup_merges:
                    tracker.exact(merge, tracks)
                    audit_decisions.append(merge)
                survivors = [row for row in members if decision.emit[id(row)] is not None]
                distinct_decision = replace(decision, members=tuple(survivors),
                    per_row_action={id(row): ACTION_KEPT_DISTINCT for row in survivors},
                    surviving_pointer="(all rows kept)", failures=(), subgroup_merges=())
                tracker.exact(distinct_decision, tracks)
                audit_decisions.append(replace(distinct_decision, members=tuple(
                    row for row in survivors if decision.per_row_action[id(row)] == ACTION_KEPT_DISTINCT)))
            else:
                tracker.exact(decision, tracks)
                audit_decisions.append(decision)
        else:
            audit_decisions.append(decision)
        decisions.append(decision)
        decision_by_key[key] = decision

    # Emit reconciled rows in original input order: single-row keys pass through;
    # multi-row keys emit only their surviving row(s) at each member's position.
    output_rows: list[dict[str, str]] = []
    output_tracks = []
    for row in rows:
        key = (row.firm_key, row.leaf)
        decision = decision_by_key.get(key)
        if decision is None:
            output_rows.append(dict(row.raw))
            if tracker is not None:
                output_tracks.append(tracks[id(row)])
            continue
        emitted = decision.emit.get(id(row))
        if emitted is not None:
            output_rows.append(emitted)
            if tracker is not None:
                output_tracks.append(tracks[id(row)])

    failures = [failure for decision in decisions for failure in decision.failures]

    near_leaf_result: NearLeafResult | None = None
    if near_leaf:
        tax = taxonomy if taxonomy is not None else load_taxonomy()
        near_leaf_result = run_near_leaf(
            output_rows, taxonomy=tax, engine=engine, model=model,
            effort=effort, runner=runner, use_llm=use_llm, context=context,
            tracker=tracker, tracked_rows=output_tracks if tracker is not None else None,
            judged_keys=frozenset() if _recorded_scope else frozenset(conflict_keys),
        )
        if tracker is not None:
            near_tracks = {id(row): track for row, track in zip(near_leaf_result.input_rows, output_tracks, strict=True)}
            for decision, verdict in zip(near_leaf_result.decisions, near_leaf_result.verdicts, strict=True):
                tracker.near(decision, verdict, near_tracks)
            emit = {key: value for decision in near_leaf_result.decisions for key, value in decision.emit.items()}
            output_tracks = [near_tracks[id(row)] for row in near_leaf_result.input_rows
                             if id(row) not in emit or emit[id(row)] is not None]
        # The near-leaf pass consumes the exact-reconciled rows and returns the new
        # master; its failures fold in alongside the exact-pass ones.
        output_rows = near_leaf_result.output_rows
        failures = failures + near_leaf_result.failures

    if tracker is not None:
        for raw, track in zip(output_rows, output_tracks, strict=True):
            status = rc.derive_review_status(track.reasons)
            origin = rc.derive_row_origin(tracker.passages[tracker.calls[cid].passage_id].evidence_origin
                                          for cid in track.contributing)
            if raw.get("review_flag") != status or raw.get("evidence_origin") != origin:
                raise ReconcileError("structured review status or evidence origin differs from the legacy row")
            raw["review_flag"], raw["evidence_origin"] = status, origin

    return ReconcileResult(
        recording_context=context, stage_provenance=captured,
        results_tracker=tracker, tracked_rows=output_tracks if tracker is not None else None,
        projection_taxonomy=(tax if near_leaf else None),
        source_order=source_order,
        output_rows=output_rows,
        audit_rows=_audit_rows(audit_decisions),
        failures=failures,
        decisions=decisions,
        single_row_key_count=sum(1 for members in groups.values() if len(members) == 1),
        multi_row_key_count=len(multi_keys),
        same_view_key_count=len(multi_keys) - len(conflict_keys),
        conflicting_key_count=len(conflict_keys),
        input_row_count=len(rows),
        output_row_count=len(output_rows),
        near_leaf=near_leaf_result,
    )


# =========================================================================== #
# Phase 3 - near-leaf reconciliation (opt-in)
#
# Runs AFTER the exact-leaf pass above, over its reconciled rows, so the 61-key
# exact baseline is preserved and never touched when --near-leaf is off. Three
# deterministic candidate lanes pull same-firm related leaves into clusters; an
# LLM partitions each cluster's rows into collective calls (merge) vs distinct
# calls (keep separate); deterministic code applies the partition, fails closed
# to needs_human on any violation, and rebuilds every taxonomy field through
# marketsrecon.taxonomy for a remapped row. Cross-firm volume is a SEPARATE advisory only.
# =========================================================================== #


@dataclass(frozen=True, slots=True)
class LeafMeta:
    """The locked-taxonomy facts a near-leaf decision needs about one leaf."""

    label: str
    tokens: frozenset[str]
    asset_class: str
    category: str
    canva: str
    number: int


def _leaf_meta(label: str, taxonomy: Taxonomy) -> LeafMeta | None:
    """LeafMeta for an exact locked label, or None when the label is not in the
    taxonomy (candidate generation skips leaves it cannot classify)."""
    try:
        entry = taxonomy.require_label(label)
    except UnknownTaxonomyLabel:
        return None
    return LeafMeta(
        label=label,
        tokens=frozenset(leaf_tokens(label)),
        asset_class=entry.asset_class,
        category=entry.asset_class_category,
        canva=entry.canva_groupings,
        number=entry.number,
    )


@dataclass(frozen=True, slots=True)
class NearLeafCandidate:
    """One deterministic same-firm near-leaf pair (an edge in the cluster graph)."""

    firm_key: str
    leaf_a: str  # ordered by locked number then label, so the pair is canonical
    leaf_b: str
    lane: str
    overlap: float


def _classify_pair(a: LeafMeta, b: LeafMeta) -> str | None:
    """Which bounded lane (if any) pairs two leaves of the SAME top-level asset
    class. Structural lane preferred when both apply; None means not a candidate."""
    if a.asset_class != b.asset_class:
        return None
    overlap = token_overlap(a.label, b.label)
    subset = a.tokens <= b.tokens or b.tokens <= a.tokens
    # Structural lane: strong token overlap plus either a subset relationship or a
    # shared taxonomy category.
    if overlap >= STRUCTURAL_MIN_OVERLAP and (subset or a.category == b.category):
        return LANE_STRUCTURAL
    # Short-label containment lane: one leaf is <=2 meaningful tokens and all of
    # them appear in the other - the low-Jaccard normalization case (e.g. AI ↔
    # IT/Tech/Telecomms (inc. AI)) the structural lane misses.
    short = (
        (0 < len(a.tokens) <= SHORT_LABEL_MAX_TOKENS and a.tokens <= b.tokens)
        or (0 < len(b.tokens) <= SHORT_LABEL_MAX_TOKENS and b.tokens <= a.tokens)
    )
    if short:
        return LANE_SHORT_LABEL
    return None


def _sibling_pair(a: LeafMeta, b: LeafMeta, claims_a: set[tuple[str, str]],
                  claims_b: set[tuple[str, str]]) -> bool:
    """Sibling-category lane: both leaves in one listed category, and a row on
    each from the same source with the same view."""
    return a.category == b.category and a.category in SIBLING_CATEGORIES and bool(claims_a & claims_b)


def generate_candidates(rows: list[Row], taxonomy: Taxonomy) -> list[NearLeafCandidate]:
    """Deterministic near-leaf candidates: distinct locked leaves under the SAME
    firm and SAME top-level asset class that pass a bounded lane. Output is
    sorted and deduplicated (one edge per unordered leaf pair)."""
    meta_cache: dict[str, LeafMeta | None] = {}

    def meta(label: str) -> LeafMeta | None:
        if label not in meta_cache:
            meta_cache[label] = _leaf_meta(label, taxonomy)
        return meta_cache[label]

    leaves_by_firm: dict[str, set[str]] = {}
    claims: dict[tuple[str, str], set[tuple[str, str]]] = {}
    firm_display: dict[str, str] = {}
    for row in rows:
        leaves_by_firm.setdefault(row.firm_key, set()).add(row.leaf)
        row_claims = claims.setdefault((row.firm_key, row.leaf), set())
        if row.structured_documents is not None:
            row_claims.update((document, row.view) for document in row.structured_documents)
        else:
            row_claims.update((title, row.view) for source in row.source_title.split("|")
                              if (title := source.strip()))
        firm_display.setdefault(row.firm_key, row.firm)

    candidates: list[NearLeafCandidate] = []
    for firm_key, leaves in leaves_by_firm.items():
        ordered = sorted(leaves)
        for i in range(len(ordered)):
            for j in range(i + 1, len(ordered)):
                ma, mb = meta(ordered[i]), meta(ordered[j])
                if ma is None or mb is None:
                    continue
                lane = _classify_pair(ma, mb)
                if lane is None and _sibling_pair(ma, mb, claims[(firm_key, ma.label)],
                                                  claims[(firm_key, mb.label)]):
                    lane = LANE_SIBLING_CATEGORY
                if lane is None:
                    continue
                lo, hi = sorted((ma, mb), key=lambda m: (m.number, m.label))
                candidates.append(
                    NearLeafCandidate(
                        firm_key=firm_key,
                        leaf_a=lo.label,
                        leaf_b=hi.label,
                        lane=lane,
                        overlap=round(token_overlap(lo.label, hi.label), 4),
                    )
                )
    candidates.sort(key=lambda c: (c.firm_key, c.leaf_a, c.leaf_b))
    return candidates


# --------------------------------------------------------------------------- #
# Cluster construction (connected components of the candidate graph, per firm)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class NearLeafCluster:
    firm: str
    firm_key: str
    leaves: tuple[str, ...]  # distinct locked labels in the cluster, sorted
    rows: tuple[Row, ...]  # every exact-reconciled row on those leaves, ordered
    meta: dict[str, LeafMeta]  # label -> LeafMeta, for prompt context
    candidates: tuple[NearLeafCandidate, ...]  # the edges that formed the cluster


def _components(nodes: set[str], edges: list[tuple[str, str]]) -> list[list[str]]:
    """Connected components over `nodes` given undirected `edges`. Deterministic:
    components and their members come back in sorted order."""
    parent = {n: n for n in nodes}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b in edges:
        parent[find(a)] = find(b)

    groups: dict[str, list[str]] = {}
    for n in nodes:
        groups.setdefault(find(n), []).append(n)
    return sorted((sorted(members) for members in groups.values()), key=lambda m: m[0])


def build_clusters(
    rows: list[Row], candidates: list[NearLeafCandidate], taxonomy: Taxonomy
) -> list[NearLeafCluster]:
    """Group candidate edges into per-firm connected components (>=2 leaves) and
    attach every exact-reconciled row on the component's leaves, in input order."""
    by_firm: dict[str, list[NearLeafCandidate]] = {}
    for cand in candidates:
        by_firm.setdefault(cand.firm_key, []).append(cand)

    rows_by_firm_leaf: dict[tuple[str, str], list[Row]] = {}
    firm_display: dict[str, str] = {}
    for row in rows:
        rows_by_firm_leaf.setdefault((row.firm_key, row.leaf), []).append(row)
        firm_display.setdefault(row.firm_key, row.firm)

    clusters: list[NearLeafCluster] = []
    for firm_key in sorted(by_firm):
        firm_cands = by_firm[firm_key]
        nodes = {c.leaf_a for c in firm_cands} | {c.leaf_b for c in firm_cands}
        edges = [(c.leaf_a, c.leaf_b) for c in firm_cands]
        for component in _components(nodes, edges):
            leaf_set = set(component)
            member_rows = [
                row
                for row in rows
                if row.firm_key == firm_key and row.leaf in leaf_set
            ]
            if len(member_rows) < 2:
                continue  # nothing to reconcile: a single row across the cluster
            meta = {label: _leaf_meta(label, taxonomy) for label in component}
            meta = {label: m for label, m in meta.items() if m is not None}
            clusters.append(
                NearLeafCluster(
                    firm=firm_display[firm_key],
                    firm_key=firm_key,
                    leaves=tuple(component),
                    rows=tuple(member_rows),
                    meta=meta,
                    candidates=tuple(
                        c for c in firm_cands if c.leaf_a in leaf_set and c.leaf_b in leaf_set
                    ),
                )
            )
    return clusters


# --------------------------------------------------------------------------- #
# Near-leaf LLM contract (partition each cluster into merge / keep-separate groups)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class NearLeafGroup:
    member_row_ids: tuple[int, ...]
    relationship: str
    canonical_leaf: str | None
    primary_row_id: int | None
    reason: str


@dataclass(frozen=True, slots=True)
class NearLeafVerdict:
    """A parsed cluster verdict, or a fail-closed sentinel (groups=(), failed)."""

    groups: tuple[NearLeafGroup, ...]
    failed: bool = False
    reason: str = ""
    model_record: object | None = field(default=None, metadata={"record": False})


_NL_FAILED_REASON = "near-leaf judge failed; cluster degraded to needs_human"
_NL_NO_LLM_REASON = "near-leaf judge skipped (--no-llm); cluster degraded to needs_human"

# Bounded near-leaf batching: each LLM call sees at most this many clusters or
# rows (whichever binds first) so a large 98-batch stays out of one giant prompt.
NEARLEAF_BATCH_MAX_CLUSTERS = 8
NEARLEAF_BATCH_MAX_ROWS = 40


def parse_nearleaf(raw_response: str) -> dict[int, NearLeafVerdict]:
    """Parse `{"clusters": [{cluster_id, groups: [...]}]}`. Validates JSON shape,
    types, unique cluster ids, and the relationship enum so `llm.call_parsed`'s
    repair loop can re-prompt. The call site adds completeness checks against
    the submitted clusters; apply time validates membership, canonical leaf,
    and partition again (fail-closed to needs_human)."""
    payload = json.loads(extract_json(raw_response))
    if not isinstance(payload, dict):
        raise ValueError("near-leaf response must be a JSON object")
    clusters_raw = payload.get("clusters")
    if not isinstance(clusters_raw, list):
        raise ValueError("near-leaf response must include a clusters list")

    out: dict[int, NearLeafVerdict] = {}
    for cluster in clusters_raw:
        if not isinstance(cluster, dict):
            raise ValueError("each cluster must be a JSON object")
        cluster_id = cluster.get("cluster_id")
        if not isinstance(cluster_id, int) or isinstance(cluster_id, bool):
            raise ValueError("each cluster needs an integer cluster_id")
        if cluster_id in out:
            raise ValueError("duplicate cluster_id")
        groups_raw = cluster.get("groups")
        if not isinstance(groups_raw, list) or not groups_raw:
            raise ValueError("each cluster needs a non-empty groups list")
        groups: list[NearLeafGroup] = []
        for group in groups_raw:
            groups.append(_parse_nearleaf_group(group))
        out[cluster_id] = NearLeafVerdict(groups=tuple(groups))
    return out


def _parse_nearleaf_group(group: object) -> NearLeafGroup:
    if not isinstance(group, dict):
        raise ValueError("each group must be a JSON object")
    ids = group.get("member_row_ids")
    if not isinstance(ids, list) or not ids or not all(
        isinstance(x, int) and not isinstance(x, bool) for x in ids
    ):
        raise ValueError("member_row_ids must be a non-empty list of integers")
    relationship = group.get("relationship")
    if relationship not in VALID_NL_RELATIONSHIPS:
        raise ValueError(
            f"relationship must be one of {', '.join(sorted(VALID_NL_RELATIONSHIPS))}; got {relationship!r}"
        )
    canonical = group.get("canonical_leaf")
    if canonical is not None and not isinstance(canonical, str):
        raise ValueError("canonical_leaf must be a string or null")
    canonical = canonical.strip() if isinstance(canonical, str) else None
    # A 2+ row group is a merge - it must name a canonical leaf up front so the
    # model gets a repair prompt rather than silently failing closed later.
    if len(ids) >= 2 and (relationship != NL_SAME_CLAIM or not canonical):
        raise ValueError("a multi-row group must be same_claim and name a canonical_leaf")
    primary = group.get("primary_row_id")
    if primary is not None and (not isinstance(primary, int) or isinstance(primary, bool)):
        raise ValueError("primary_row_id must be an integer or null")
    reason = group.get("reason", "")
    if not isinstance(reason, str):
        raise ValueError("group reason must be a string")
    return NearLeafGroup(
        member_row_ids=tuple(ids),
        relationship=relationship,
        canonical_leaf=canonical or None,
        primary_row_id=primary,
        reason=reason.strip(),
    )


def _complete_nearleaf_parser(inputs: dict) -> Callable[[str], dict[int, NearLeafVerdict]]:
    """``parse_nearleaf`` that also checks each verdict against its submitted cluster.

    Every submitted cluster needs exactly one verdict and no other cluster may
    appear. A cluster's groups must partition its submitted row ids. A merge
    group must name the leaf of one of its member rows and, when its
    rows hold different views, a ``primary_row_id`` among its members. An
    incomplete response raises ``ValueError``, so the call's normal repair runs.
    The record names ``parse_nearleaf``: these checks only reject, and an
    accepted payload is exactly that parser's. Apply-time validation still
    fails closed on anything else.
    """
    submitted = {cluster["cluster_id"]: cluster for cluster in inputs["clusters"]}

    @functools.wraps(parse_nearleaf)
    def parser(raw_response: str) -> dict[int, NearLeafVerdict]:
        verdicts = parse_nearleaf(raw_response)
        missing = sorted(set(submitted) - set(verdicts))
        unknown = sorted(set(verdicts) - set(submitted))
        if missing or unknown:
            raise ValueError(f"near-leaf response must give exactly one verdict for each submitted "
                             f"cluster_id: missing {missing}, not submitted {unknown}")
        for cluster_id, verdict in verdicts.items():
            cluster = submitted[cluster_id]
            views = {row["row_id"]: row["view"] for row in cluster["rows"]}
            row_leaves = {row["row_id"]: row["leaf"] for row in cluster["rows"]}
            ids = sorted(rid for group in verdict.groups for rid in group.member_row_ids)
            if ids != sorted(views):
                raise ValueError(f"cluster {cluster_id} groups must partition its row_ids {sorted(views)}: "
                                 f"each row_id in exactly one group")
            for group in verdict.groups:
                members = group.member_row_ids
                if len(members) < 2:
                    continue
                if group.canonical_leaf not in {row_leaves[rid] for rid in members}:
                    raise ValueError(f"cluster {cluster_id} canonical_leaf {group.canonical_leaf!r} "
                                     f"is not one of the leaves of the group's member rows")
                if len({views[rid] for rid in members}) > 1 and group.primary_row_id not in members:
                    raise ValueError(f"cluster {cluster_id} merges different views, so primary_row_id "
                                     f"must be one of its member_row_ids {list(members)}")
        return verdicts

    return parser


def _batch_clusters(clusters: list[NearLeafCluster]) -> list[list[int]]:
    """Split cluster indices into bounded batches (cluster and row caps). Clusters
    arrive firm-grouped (build_clusters iterates firms in order), so a batch stays
    close to one firm without a hard firm boundary."""
    batches: list[list[int]] = []
    current: list[int] = []
    rows = 0
    for i, cluster in enumerate(clusters):
        if current and (
            len(current) >= NEARLEAF_BATCH_MAX_CLUSTERS
            or rows + len(cluster.rows) > NEARLEAF_BATCH_MAX_ROWS
        ):
            batches.append(current)
            current, rows = [], 0
        current.append(i)
        rows += len(cluster.rows)
    if current:
        batches.append(current)
    return batches


def _nearleaf_cluster_input(local_id: int, cluster: NearLeafCluster) -> dict:
    return {
        "cluster_id": local_id,
        "firm": cluster.firm,
        "leaves": [
            {
                "label": label,
                "category": m.category,
                "asset_class": m.asset_class,
                "canva_grouping": m.canva,
                "locked_order": m.number,
            }
            for label, m in sorted(cluster.meta.items(), key=lambda kv: kv[1].number)
        ],
        "rows": [
            {
                "row_id": rid,
                "leaf": row.leaf,
                "view": row.view,
                "source_title": row.source_title,
                "date": row.date,
                "full_commentary": row.commentary,
                "candidate_reason": _candidate_reason(cluster, row.leaf),
                **({"scope": row.scope} if row.scope else {}),
                **({"horizon": row.horizon} if row.horizon else {}),
            }
            for rid, row in enumerate(cluster.rows)
        ],
    }


def nearleaf_verdicts(
    clusters: list[NearLeafCluster],
    *,
    engine: str,
    model: str | None,
    effort: str | None,
    runner: Runner | None = None,
    context: RecordingContext | None = None,
    use_llm: bool = True,
) -> dict[int, NearLeafVerdict]:
    """Near-leaf judge pass over the clusters, in bounded batches. Returns
    {global cluster index: Verdict}. A response without exactly one valid
    verdict per cluster is repaired; any failure that remains degrades THAT
    batch's clusters to a fail-closed needs_human verdict - never a crash."""
    if not clusters:
        return {}
    if not use_llm:
        return {
            i: NearLeafVerdict((), failed=True, reason=_NL_NO_LLM_REASON)
            for i in range(len(clusters))
        }

    context = require_context(context).for_stage("reconcile_nearleaf", source_id=None, chunk_id=None)
    out: dict[int, NearLeafVerdict] = {}
    for batch in _batch_clusters(clusters):
        inputs = {
            "clusters": [
                _nearleaf_cluster_input(local_id, clusters[global_i])
                for local_id, global_i in enumerate(batch)
            ]
        }
        try:
            result = llm.call_parsed(
                RECONCILE_NEARLEAF_PROMPT,
                inputs,
                engine=engine,
                model=model,
                effort=effort,
                runner=runner,
                parser=_complete_nearleaf_parser(inputs), context=context,
            )
            payload: dict[int, NearLeafVerdict] = result.payload
            reference = _model_record(result)
        except RecordingError:
            raise
        except Exception:  # noqa: BLE001 - a failed batch degrades its clusters, never crashes
            payload = {}
            reference = None
        for local_id, global_i in enumerate(batch):
            out[global_i] = replace(payload.get(
                local_id, NearLeafVerdict((), failed=True, reason=_NL_FAILED_REASON)
            ), model_record=reference)
    return out


def _candidate_reason(cluster: NearLeafCluster, leaf: str) -> str:
    """A short 'lexical rule that pulled this leaf in' note for the prompt."""
    for cand in cluster.candidates:
        if leaf in (cand.leaf_a, cand.leaf_b):
            other = cand.leaf_b if leaf == cand.leaf_a else cand.leaf_a
            return f"{cand.lane} lane with '{other}' (token overlap {cand.overlap})"
    return ""


# --------------------------------------------------------------------------- #
# Deterministic apply: partition -> merge / supersede / keep, fail closed
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class NearLeafRowAudit:
    firm: str
    original_leaf: str
    canonical_leaf: str
    view: str
    source: str
    date: str
    join_type: str
    candidate_generation_rule: str
    token_overlap: str
    relationship_verdict: str
    mapping_action: str
    mapping_reason: str
    review_required: str


@dataclass(frozen=True, slots=True)
class NearLeafClusterDecision:
    cluster: NearLeafCluster
    emit: dict[int, dict[str, str] | None]  # id(row) -> emitted row, or None to drop
    failures: tuple[ReconcileFailure, ...]
    audits: tuple[NearLeafRowAudit, ...]
    action_bucket: str  # merged | mixed | kept | needs_human
    # Distinct original leaves in each merged group (for the coverage advisory's
    # near_leaf_action flag - a pair is "acted" when both its leaves sit in one set).
    merged_leaf_sets: tuple[frozenset[str], ...] = ()
    applied_groups: tuple[NearLeafGroup, ...] = ()


def _cluster_rule(cluster: NearLeafCluster) -> tuple[str, str]:
    """(candidate_generation_rule, token_overlap) summary for a cluster's audit -
    the lanes and the max overlap across its edges."""
    lanes = sorted({c.lane for c in cluster.candidates})
    overlap = max((c.overlap for c in cluster.candidates), default=0.0)
    return " + ".join(lanes), f"{overlap:.4f}"


def _keep_cluster(
    cluster: NearLeafCluster, action: str, verdict_label: str, reason: str
) -> NearLeafClusterDecision:
    """needs_human / all-distinct: every row survives. needs_human forces review."""
    rule, overlap = _cluster_rule(cluster)
    force_review = action == NL_ACTION_NEEDS_HUMAN
    emit: dict[int, dict[str, str] | None] = {}
    audits: list[NearLeafRowAudit] = []
    for row in cluster.rows:
        out = dict(row.raw)
        if force_review and (row.review_flag or "none") == "none":
            out["review_flag"] = "review"
        emit[id(row)] = out
        audits.append(
            NearLeafRowAudit(
                firm=cluster.firm, original_leaf=row.leaf, canonical_leaf="",
                view=row.view, source=row.source_title, date=row.date,
                join_type="near_leaf", candidate_generation_rule=rule, token_overlap=overlap,
                relationship_verdict=verdict_label, mapping_action=action,
                mapping_reason=reason, review_required="true" if force_review else "false",
            )
        )
    bucket = "needs_human" if force_review else "kept"
    return NearLeafClusterDecision(cluster, emit, (), tuple(audits), bucket)


def _nearleaf_merge(
    members: list[Row], canonical_leaf: str, primary: Row, taxonomy: Taxonomy
) -> dict[str, str]:
    """Merge members onto the validated canonical leaf, rebuilding ALL four
    taxonomy output fields from marketsrecon.taxonomy (never just Sub-Asset Class). The
    primary row's view survives; Source/URL/Date pipe-joined; commentary labeled
    and ||||-merged with the primary first; primary confidence; review forced."""
    ordered = [primary, *[m for m in members if m is not primary]]
    merged = dict(primary.raw)
    merged.update(taxonomy.output_fields_for(canonical_leaf))  # all 4 taxonomy fields
    merged["View"] = primary.view
    merged["Source"] = _pipe_join_dedupe([m.source_title for m in members])
    merged["URL"] = _pipe_join_dedupe([m.url for m in members])
    merged["Date"] = _pipe_join_dedupe([m.date for m in members])
    merged.update(_merged_commentary_columns(ordered))
    merged["confidence"] = primary.raw.get("confidence", "")
    merged["band"] = primary.band
    # A near-leaf merge is a judgment (related leaves read as one call): the
    # survivor is flagged and says which assets were folded in, so the flag is
    # explained on the row itself (and recomputable from the notes later).
    others = [m.leaf for m in members if m is not primary]
    append_note(
        merged,
        "Merged from related assets: "
        + ", ".join(f"'{leaf}'" for leaf in others)
        + f" (read as one call on '{canonical_leaf}'; review recommended).",
    )
    merged["review_flag"] = _or_review_flags(["review", *[m.review_flag for m in members]])
    return merged


def apply_cluster(
    cluster: NearLeafCluster, verdict: NearLeafVerdict, taxonomy: Taxonomy
) -> NearLeafClusterDecision:
    """Turn one cluster verdict into emitted rows + failures + audits.

    Fails CLOSED to needs_human (keep all rows, force review) on any contract
    violation: the response failed, the groups don't partition the cluster's rows,
    a merge group names a canonical leaf outside its member leaves, or a
    conflicting-view merge omits a valid primary."""
    if verdict.failed:
        return _keep_cluster(cluster, NL_ACTION_NEEDS_HUMAN, "needs_human", verdict.reason)

    n = len(cluster.rows)
    # Partition check: every row id exactly once, no strangers.
    seen: list[int] = []
    for group in verdict.groups:
        seen.extend(group.member_row_ids)
    if sorted(seen) != list(range(n)):
        return _keep_cluster(
            cluster, NL_ACTION_NEEDS_HUMAN, "needs_human",
            "near-leaf groups did not partition the cluster's rows",
        )

    rule, overlap = _cluster_rule(cluster)
    emit: dict[int, dict[str, str] | None] = {}
    failures: list[ReconcileFailure] = []
    audits: list[NearLeafRowAudit] = []
    merged_leaf_sets: list[frozenset[str]] = []
    saw_merge = False
    saw_cross_view = False
    applied_groups: list[NearLeafGroup] = []
    for group in verdict.groups:
        distinct = [identifier for rid in group.member_row_ids
                    for identifier in cluster.rows[rid].distinct_decisions]
        if len(distinct) != len(set(distinct)):
            # The exact pass already resolved which rows must stay separate.
            # Reject this proposal without discarding independent judgments.
            applied_groups.extend(
                NearLeafGroup((rid,), NL_DISTINCT, None, None,
                              "near-leaf merge rejected because exact reconciliation kept the stances distinct")
                for rid in group.member_row_ids
            )
        else:
            applied_groups.append(group)

    for group in applied_groups:
        members = [cluster.rows[rid] for rid in group.member_row_ids]
        if len(members) == 1:
            row = members[0]
            emit[id(row)] = dict(row.raw)
            audits.append(_row_audit(cluster, row, "", NL_ACTION_KEPT, group.relationship,
                                     group.reason, rule, overlap, review=False))
            continue

        # A merge group. Validate the canonical leaf and the primary.
        canonical = group.canonical_leaf
        if canonical not in {row.leaf for row in members} or not taxonomy.is_valid_label(canonical):
            return _keep_cluster(
                cluster, NL_ACTION_NEEDS_HUMAN, "needs_human",
                f"canonical leaf {canonical!r} is not one of the group's locked leaves",
            )
        views = {m.view for m in members}
        if len(views) == 1:
            primary = max(members, key=lambda m: (m.confidence or 0))
        else:
            saw_cross_view = True
            primary = next((m for i, m in zip(group.member_row_ids, members)
                            if i == group.primary_row_id), None)
            if primary is None:
                return _keep_cluster(
                    cluster, NL_ACTION_NEEDS_HUMAN, "needs_human",
                    "conflicting-view near-leaf merge did not name a valid primary_row_id",
                )

        saw_merge = True
        merged_leaf_sets.append(frozenset(m.leaf for m in members))
        merged = _nearleaf_merge(members, canonical, primary, taxonomy)
        emit[id(primary)] = merged
        audits.append(_row_audit(cluster, primary, canonical, NL_ACTION_WINNER,
                                 group.relationship, group.reason, rule, overlap, review=True))
        for loser in members:
            if loser is primary:
                continue
            emit[id(loser)] = None
            if len(views) == 1:
                code, action = REASON_NEAR_LEAF_MERGED, NL_ACTION_MERGED
                note = (
                    f"same {loser.view} view on near-leaf '{loser.leaf}' merged into the kept "
                    f"'{canonical}' row from {primary.source_title}; wording preserved in the "
                    f"merged commentary"
                )
            else:
                code, action = REASON_NEAR_LEAF_SUPERSEDED, NL_ACTION_SUPERSEDED
                note = (
                    f"{loser.view} on '{loser.leaf}' folded into {primary.source_title}'s "
                    f"{primary.view} on '{canonical}' as the more relevant collective call; "
                    f"flagged for review"
                )
            failures.append(
                ReconcileFailure(code, cluster.firm, loser.source_title, loser.leaf, loser.view, note)
            )
            audits.append(_row_audit(cluster, loser, canonical, action, group.relationship,
                                     group.reason, rule, overlap, review=True))

    bucket = "mixed" if (saw_merge and saw_cross_view) else ("merged" if saw_merge else "kept")
    return NearLeafClusterDecision(
        cluster, emit, tuple(failures), tuple(audits), bucket, tuple(merged_leaf_sets), tuple(applied_groups)
    )


def _row_audit(
    cluster: NearLeafCluster, row: Row, canonical: str, action: str, relationship: str,
    reason: str, rule: str, overlap: str, *, review: bool,
) -> NearLeafRowAudit:
    return NearLeafRowAudit(
        firm=cluster.firm, original_leaf=row.leaf, canonical_leaf=canonical,
        view=row.view, source=row.source_title, date=row.date, join_type="near_leaf",
        candidate_generation_rule=rule, token_overlap=overlap,
        relationship_verdict=relationship, mapping_action=action, mapping_reason=reason,
        review_required="true" if review else "false",
    )


# --------------------------------------------------------------------------- #
# Cross-firm broad/specific coverage advisory (volume is CONTEXT ONLY)
# --------------------------------------------------------------------------- #

COVERAGE_COLUMNS = (
    "broad_leaf",
    "specific_leaf",
    "asset_class",
    "broad_firm_count",
    "specific_firm_count",
    "broad_row_count",
    "specific_row_count",
    "firms_with_both",
    "near_leaf_action",
    "human_review_advisory",
)


def coverage_advisory(
    rows: list[Row], taxonomy: Taxonomy, merged_leaf_sets: list[frozenset[str]] | None = None
) -> list[dict[str, str]]:
    """Deterministic cross-firm broad↔specific coverage table. For every pair of
    locked leaves (any firm) where one leaf's meaningful tokens are a strict subset
    of the other's under the same asset class, report volume on each side. Volume
    is CONTEXT ONLY - it never chooses a canonical leaf. `merged_leaf_sets` marks
    which broad/specific pairs the near-leaf pass actually merged for some firm (a
    pair is flagged when both its leaves fall inside one merged set)."""
    merged_leaf_sets = merged_leaf_sets or []
    firms_by_leaf: dict[str, set[str]] = {}
    rowcount_by_leaf: dict[str, int] = {}
    for row in rows:
        firms_by_leaf.setdefault(row.leaf, set()).add(row.firm_key)
        rowcount_by_leaf[row.leaf] = rowcount_by_leaf.get(row.leaf, 0) + 1

    metas = {leaf: _leaf_meta(leaf, taxonomy) for leaf in firms_by_leaf}
    metas = {leaf: m for leaf, m in metas.items() if m is not None}
    labels = sorted(metas)

    out: list[dict[str, str]] = []
    for i in range(len(labels)):
        for j in range(i + 1, len(labels)):
            a, b = metas[labels[i]], metas[labels[j]]
            if a.asset_class != b.asset_class:
                continue
            if a.tokens < b.tokens:
                broad, specific = a, b
            elif b.tokens < a.tokens:
                broad, specific = b, a
            else:
                continue  # not a strict broad/specific containment
            both = firms_by_leaf[broad.label] & firms_by_leaf[specific.label]
            pair = {broad.label, specific.label}
            acted = any(pair <= s for s in merged_leaf_sets)
            advisory = (
                "same firm(s) carry both - candidate for near-leaf review"
                if both
                else "cross-firm coverage split across the broad and specific leaf"
            )
            out.append(
                {
                    "broad_leaf": broad.label,
                    "specific_leaf": specific.label,
                    "asset_class": broad.asset_class,
                    "broad_firm_count": str(len(firms_by_leaf[broad.label])),
                    "specific_firm_count": str(len(firms_by_leaf[specific.label])),
                    "broad_row_count": str(rowcount_by_leaf[broad.label]),
                    "specific_row_count": str(rowcount_by_leaf[specific.label]),
                    "firms_with_both": str(len(both)),
                    "near_leaf_action": "merged" if acted else "",
                    "human_review_advisory": advisory,
                }
            )
    out.sort(key=lambda r: (r["asset_class"], r["broad_leaf"], r["specific_leaf"]))
    return out


# --------------------------------------------------------------------------- #
# Near-leaf orchestration (over the exact-reconciled rows)
# --------------------------------------------------------------------------- #


@dataclass
class NearLeafResult:
    output_rows: list[dict[str, str]]
    failures: list[ReconcileFailure]
    audit_rows: list[dict[str, str]]
    coverage_rows: list[dict[str, str]]
    cluster_count: int
    candidate_count: int
    merged_count: int
    superseded_count: int
    kept_count: int
    needs_human_count: int
    decisions: tuple[NearLeafClusterDecision, ...] = ()
    verdicts: tuple[NearLeafVerdict, ...] = ()
    input_rows: tuple[Row, ...] = ()


NEARLEAF_AUDIT_COLUMNS = (
    "Firm",
    "original_leaf",
    "canonical_leaf",
    "row_view",
    "row_source",
    "row_date",
    "join_type",
    "candidate_generation_rule",
    "token_overlap",
    "relationship_verdict",
    "mapping_action",
    "review_required",
    "mapping_reason",
)


def _audit_to_row(a: NearLeafRowAudit) -> dict[str, str]:
    return {
        "Firm": a.firm,
        "original_leaf": a.original_leaf,
        "canonical_leaf": a.canonical_leaf,
        "row_view": a.view,
        "row_source": a.source,
        "row_date": a.date,
        "join_type": a.join_type,
        "candidate_generation_rule": a.candidate_generation_rule,
        "token_overlap": a.token_overlap,
        "relationship_verdict": a.relationship_verdict,
        "mapping_action": a.mapping_action,
        "review_required": a.review_required,
        "mapping_reason": a.mapping_reason,
    }


def run_near_leaf(
    exact_output_rows: list[dict[str, str]],
    *,
    taxonomy: Taxonomy,
    engine: str,
    model: str | None,
    effort: str | None,
    runner: Runner | None = None,
    context: RecordingContext | None = None,
    use_llm: bool = True,
    tracker=None,
    tracked_rows=None,
    judged_keys: frozenset[tuple[str, str]] = frozenset(),
) -> NearLeafResult:
    """Near-leaf pass over the EXACT-reconciled rows. Generates candidates, builds
    per-firm clusters, judges each with the LLM, applies the partition
    deterministically (fail-closed), and emits reconciled rows + failures + audit +
    the standalone coverage advisory. Rows outside any cluster pass through."""
    rows = [row_from_raw(raw, "reconciled", i) for i, raw in enumerate(exact_output_rows)]
    if tracker is not None:
        from marketsrecon import results as rc
        from marketsrecon.commentary import Segment
        from marketsrecon.csvio import clean_cell
        rows = [replace(row, review_flag=rc.derive_review_status(track.reasons),
                        structured_origin=rc.derive_row_origin(
                            tracker.passages[tracker.calls[cid].passage_id].evidence_origin for cid in track.contributing),
                        structured_commentary=Commentary(tuple(
                            Segment(clean_cell(p.source_title), clean_cell(p.locator.display), clean_cell(p.reasoning),
                                    clean_cell(" ... ".join(p.spans)), p.locator.cited_pages, p.evidence_origin,
                                    p.document_version_id, tracker.documents[p.document_version_id].source_id)
                            for cid in track.contributing for p in (tracker.passages[tracker.calls[cid].passage_id],)),
                            row.raw.get("Reviewer Notes", "")),
                        structured_documents=tracker.document_ids(track.contributing),
                        scope=tracker.candidates[tracker.calls[track.primary].candidate_id].scope,
                        horizon=tracker.candidates[tracker.calls[track.primary].candidate_id].horizon,
                        distinct_decisions=frozenset(track.distinct_decisions))
                for row, track in zip(rows, tracked_rows, strict=True)]
    # The exact pass already fixed the call for each conflicting exact leaf.
    # Keep those results in the output and coverage report.
    eligible = [row for row in rows if (row.firm_key, row.leaf) not in judged_keys]
    candidates = generate_candidates(eligible, taxonomy)
    clusters = build_clusters(eligible, candidates, taxonomy)
    verdicts = nearleaf_verdicts(
        clusters, engine=engine, model=model, effort=effort, runner=runner, use_llm=use_llm, context=context
    )

    decisions = [apply_cluster(clusters[i], verdicts[i], taxonomy) for i in range(len(clusters))]
    emit: dict[int, dict[str, str] | None] = {}
    for decision in decisions:
        emit.update(decision.emit)

    output_rows: list[dict[str, str]] = []
    for row in rows:
        if id(row) in emit:
            emitted = emit[id(row)]
            if emitted is not None:
                output_rows.append(emitted)
        else:
            output_rows.append(dict(row.raw))

    failures = [f for d in decisions for f in d.failures]
    audit_rows = [_audit_to_row(a) for d in decisions for a in d.audits]

    merged_leaf_sets = [s for d in decisions for s in d.merged_leaf_sets]
    coverage = coverage_advisory(rows, taxonomy, merged_leaf_sets)

    merged = sum(1 for f in failures if f.reason_code == REASON_NEAR_LEAF_MERGED)
    superseded = sum(1 for f in failures if f.reason_code == REASON_NEAR_LEAF_SUPERSEDED)
    kept = sum(1 for d in decisions if d.action_bucket == "kept")
    needs_human = sum(1 for d in decisions if d.action_bucket == "needs_human")

    return NearLeafResult(
        output_rows=output_rows,
        failures=failures,
        audit_rows=audit_rows,
        coverage_rows=coverage,
        cluster_count=len(clusters),
        candidate_count=len(candidates),
        merged_count=merged,
        superseded_count=superseded,
        kept_count=kept,
        needs_human_count=needs_human,
        decisions=tuple(decisions), verdicts=tuple(verdicts[i] for i in range(len(clusters))), input_rows=tuple(rows),
    )


# --------------------------------------------------------------------------- #
# Output rendering
# --------------------------------------------------------------------------- #


def conflict_outcomes(decisions) -> dict[str, int]:
    """Conflict counts by outcome. `decided_by_recency` overlaps the others: it
    counts conflicts where the newest document dropped older rows."""
    rules = [decision.precedence_rule for decision in decisions
             if decision.action_bucket in {"rule_resolved", "rule_uncertain"}]
    base = [rule.removeprefix(RECENCY_PREFIX) for rule in rules]
    return {
        "majority": sum(rule == RULE_MAJORITY for rule in base),
        "recency_single_view": sum(rule == RULE_RECENCY for rule in base),
        "two_row_uncertain": sum(rule == RULE_TWO_ROWS for rule in base),
        "tie_uncertain": sum(rule == RULE_TIE for rule in base),
        "decided_by_recency": sum(rule == RULE_RECENCY or rule.startswith(RECENCY_PREFIX) for rule in rules),
    }


def render_summary(result: ReconcileResult, paths: list[Path]) -> str:
    action_counts: Counter[str] = Counter()
    for decision in result.decisions:
        for action in decision.per_row_action.values():
            action_counts[action] += 1
    needs_human = [d for d in result.decisions if d.action_bucket in {"needs_human", "rule_uncertain"}]

    lines: list[str] = []
    lines.append("# Firm-reconcile summary")
    lines.append("")
    lines.append(
        "Reconciliation groups calls by normalized firm and taxonomy leaf. "
        "Same views merge. For conflicting views, the newest document decides when "
        "every row is dated; two rows give UNCERTAIN; three or more give the most "
        "common view, and a tie gives UNCERTAIN. Each conflict yields one row for review."
    )
    lines.append("")
    lines.append("## Inputs")
    lines.append("")
    for path in paths:
        lines.append(f"- {path}")
    if result.results_tracker is not None and result.results_tracker.qualifier_experiment:
        lines.append("- Qualifier carry-through was enabled with `--qualifier-experiment`.")
    lines.append("")
    lines.append("## Row totals")
    lines.append("")
    lines.append(f"- input rows: {result.input_row_count}")
    lines.append(f"- reconciled output rows: {result.output_row_count}")
    lines.append(f"- rows removed (merged/superseded away): {result.input_row_count - result.output_row_count}")
    lines.append("")
    lines.append("## Keys")
    lines.append("")
    lines.append(f"- single-row keys (passed through untouched): {result.single_row_key_count}")
    lines.append(f"- multi-row keys: {result.multi_row_key_count}")
    lines.append(f"  - all-same-view: {result.same_view_key_count}")
    lines.append(f"  - conflicting views: {result.conflicting_key_count}")
    lines.append("")
    for label, count in conflict_outcomes(result.decisions).items():
        lines.append(f"- conflicts {label.replace('_', ' ')}: {count}")
    lines.append("")
    lines.append("## Per-action row counts")
    lines.append("")
    for action in (ACTION_WINNER, ACTION_MERGED, ACTION_SUPERSEDED, ACTION_KEPT_DISTINCT, ACTION_NEEDS_HUMAN):
        lines.append(f"- `{action}`: {action_counts.get(action, 0)}")
    lines.append("")
    lines.append("## Needs-human keys")
    lines.append("")
    if needs_human:
        for decision in needs_human:
            views = " | ".join(row.view for row in decision.members)
            reason = decision.scope.reason or decision.precedence_rule
            lines.append(
                f"- **{decision.firm} / {decision.leaf}** (views: {views}) - {reason}"
            )
    else:
        lines.append("_None._")
    lines.append("")
    nl = result.near_leaf
    if nl is not None:
        lines.append("## Near-leaf pass (Phase 3)")
        lines.append("")
        lines.append(
            "A second deterministic-candidate + LLM-partition pass over the "
            "exact-reconciled rows: same-firm related leaves are clustered by two "
            "bounded lexical lanes and one same-source sibling-category lane, an "
            "LLM groups each cluster's rows into "
            "collective calls (merged onto a validated canonical leaf) vs distinct "
            "calls (kept), and any contract violation fails closed to needs_human. "
            "Every near-leaf survivor is flagged for review in this first run."
        )
        lines.append("")
        lines.append(f"- near-leaf candidate pairs: {nl.candidate_count}")
        lines.append(f"- clusters judged: {nl.cluster_count}")
        lines.append(f"- rows merged away (same-view): {nl.merged_count}")
        lines.append(f"- rows superseded (cross-view collective pick): {nl.superseded_count}")
        lines.append(f"- clusters kept fully separate: {nl.kept_count}")
        lines.append(f"- clusters failed closed to needs_human: {nl.needs_human_count}")
        lines.append(f"- broad/specific coverage advisory rows: {len(nl.coverage_rows)}")
        lines.append("")

    lines.append("## Scope - what this stage does NOT do")
    lines.append("")
    if nl is None:
        lines.append(
            "- **Exact firm+leaf join only.** Adjacent leaves (\"US Duration\" vs "
            "\"US Treasuries\") are NOT merged; near-leaf matching is the opt-in "
            "Phase 3 pass (`--near-leaf`), v1.2 backlog item 6 in `ROADMAP.md`."
        )
    else:
        lines.append(
            "- **Cross-firm volume never decides a mapping.** Broad/specific volume "
            "is a standalone advisory (`taxonomy-coverage-review.csv`); the canonical "
            "leaf is chosen from commentary evidence, never by row counts."
        )
    lines.append(
        "- **No LLM-invented numbers.** Every merge, precedence, and near-leaf "
        "decision is deterministic code over categorical LLM judgments; the model "
        "never invents a label, a number, or a surviving row. Any LLM failure "
        "degrades that key/cluster to needs_human."
    )
    lines.append("")
    return "\n".join(lines)


def write_outputs(
    result: ReconcileResult, out_dir: Path, paths: list[Path], *,
    generated_at: str | None = None, include_client_export: bool = True, results_label: str | None = None,
) -> dict[str, Path]:
    """Write output.csv, reconcile-audit.csv, reconcile-summary.md, and the
    reconcile failure rows (client-shaped, for inspection / combine).

    ``results_label`` names the results batch, from which its batch id is
    derived; it defaults to the recording context's run id.
    """
    from marketsrecon import results as rc

    problems = rc.firm_leaf_problems((row["Firm"], row["Sub-Asset Class"]) for row in result.output_rows)
    if problems:
        raise rc.ResultsValidationError(problems)
    all_failure_rows = None
    reconcile_failure_rows = [failure.client_row() for failure in result.failures]
    projected_artifacts = {}
    if result.results_tracker is not None:
        from marketsrecon import result_projection
        from marketsrecon.csvio import clean_cell, read_csv
        from marketsrecon.recording import atomic_json
        records = result.results_tracker.finish(
            [row_from_raw(raw, "reconciled", i) for i, raw in enumerate(result.output_rows)],
            result.tracked_rows,
            result.recording_context.run_id if results_label is None else results_label,
            generated_at=generated_at,
        )
        output = result_projection.output_rows(records)
        audit = result_projection.exact_audit_rows(records)
        all_failure_rows, reconcile_failures = result_projection.failure_client_rows(records)
        comparisons = [("output", result.output_rows, output, OUTPUT_COLUMNS, True),
                       ("exact audit", result.audit_rows, audit, AUDIT_COLUMNS, True),
                       ("reconcile failures", [f.client_row() for f in result.failures],
                        reconcile_failures, CLIENT_FAILURE_COLUMNS, True)]
        from marketsrecon.assemble import FAILURE_COLUMNS
        from marketsrecon.pagecheck import AUDIT_COLUMNS as PAGECHECK_COLUMNS
        for filename, renderer, columns, label in (
            ("failures.csv", result_projection.source_failure_rows, FAILURE_COLUMNS, "source failures"),
            ("pagecheck-audit.csv", result_projection.pagecheck_rows, PAGECHECK_COLUMNS, "source page audit"),
        ):
            present = [path.parent / filename for path in paths if (path.parent / filename).is_file()]
            if present:
                legacy = [row for path in present for row in read_csv(path, spreadsheet_escaped=True)[1]]
                comparisons.append((label, legacy, renderer(records), columns, result.source_order is None))
        if result.near_leaf is not None:
            near_audit = result_projection.near_leaf_audit_rows(records)
            coverage = result_projection.coverage_rows(records, result.projection_taxonomy or load_taxonomy())
            comparisons.append(("near-leaf audit", result.near_leaf.audit_rows, near_audit, NEARLEAF_AUDIT_COLUMNS, True))
            comparisons.append(("coverage advisory", result.near_leaf.coverage_rows, coverage, COVERAGE_COLUMNS, True))
        for name, legacy, projected, columns, same_order in comparisons:
            legacy_values = [tuple(clean_cell(row.get(col, "")) for col in columns) for row in legacy]
            projected_values = [tuple(clean_cell(row.get(col, "")) for col in columns) for row in projected]
            matches = legacy_values == projected_values if same_order else Counter(legacy_values) == Counter(projected_values)
            if not matches:
                raise ReconcileError(f"authoritative {name} projection differs from legacy output")
        # Publish only validated, fully projected records. An interrupted write
        # cannot expose a partial results file.
        if generated_at is None:
            now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            records = replace(records, batch=replace(records.batch, generated_at=now))
        atomic_json(out_dir / "results.json", rc.to_plain(records))
        reconcile_failure_rows = reconcile_failures
        projected_artifacts = {
            "results": out_dir / "results.json",
            "source_failures": write_csv(out_dir / "failures.csv", FAILURE_COLUMNS,
                result_projection.source_failure_rows(records)),
            "pagecheck_audit": write_csv(out_dir / "pagecheck-audit.csv", PAGECHECK_COLUMNS,
                result_projection.pagecheck_rows(records)),
            "all_failures": write_csv(out_dir / "all-failures.csv", CLIENT_FAILURE_COLUMNS,
                all_failure_rows, spreadsheet_safe=False),
        }
        result.output_rows = output
        result.audit_rows = audit
        if result.near_leaf is not None:
            result.near_leaf.audit_rows = near_audit
            result.near_leaf.coverage_rows = coverage
    out_dir.mkdir(parents=True, exist_ok=True)

    output_path = write_csv(out_dir / "output.csv", OUTPUT_COLUMNS, result.output_rows, spreadsheet_safe=False)
    audit_path = write_csv(out_dir / "reconcile-audit.csv", AUDIT_COLUMNS, result.audit_rows, spreadsheet_safe=False)

    summary_path = out_dir / "reconcile-summary.md"
    summary_provenance = provenance.stage_lines(
        "reconcile", paths, context=result.recording_context, captured=result.stage_provenance,
    )
    summary_path.write_text(render_summary(result, paths) + "\n" + "\n".join(summary_provenance), encoding="utf-8")

    failures_path = write_csv(
        out_dir / "reconcile-failures-client.csv",
        CLIENT_FAILURE_COLUMNS,
        reconcile_failure_rows,
        spreadsheet_safe=True,
    )

    if include_client_export:
        from marketsrecon.export import export, write_client_files

        if result.results_tracker is not None:
            export(projected_artifacts["results"], out_dir)
        else:
            write_client_files(out_dir, result.output_rows, all_failure_rows)

    written = {
        **projected_artifacts,
        "output": output_path,
        "audit": audit_path,
        "summary": summary_path,
        "failures": failures_path,
    }

    # Phase 3 artifacts, written only when the near-leaf pass ran.
    if result.near_leaf is not None:
        written["nearleaf_audit"] = write_csv(
            out_dir / "reconcile-nearleaf-audit.csv", NEARLEAF_AUDIT_COLUMNS, result.near_leaf.audit_rows, spreadsheet_safe=False
        )
        written["coverage"] = write_csv(
            out_dir / "taxonomy-coverage-review.csv", COVERAGE_COLUMNS, result.near_leaf.coverage_rows
        )

    return written


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def _resolve_model(engine: str, model: str | None) -> str | None:
    """Resolve this stage's claude default; other engines pass through."""
    return resolve_model(engine, model, "claude-opus-5-5" if engine == "claude" else None)


def build_parser() -> argparse.ArgumentParser:
    """The reconcile CLI parser. Extracted so the no-flags scope-gate defaults
    (the model matrix) are testable."""
    parser = argparse.ArgumentParser(
        prog="python -m marketsrecon.reconcile",
        description="Post-run firm-reconcile stage with a dual-confidence audit trail.",
    )
    parser.add_argument("--outputs", required=True, nargs="+", type=Path, help="one or more frozen run output.csv files")
    parser.add_argument("--out-dir", required=True, type=Path, help="directory for the reconciled output + audit + summary")
    parser.add_argument("--engine", default="claude", help="LLM engine for reconciliation (default: claude)")
    parser.add_argument("--model", default=None, help="reconciliation model (Claude defaults to claude-opus-5-5, Codex to gpt-5.5)")
    parser.add_argument("--effort", default="medium", help="reasoning effort (default: medium)")
    parser.add_argument("--no-llm", action="store_true", help="skip the near-leaf model judgment")
    parser.add_argument(
        "--near-leaf",
        action="store_true",
        help="also reconcile related taxonomy leaves with the same model",
    )
    parser.add_argument(
        "--qualifier-experiment", action="store_true",
        help="carry validated qualifiers from superseded rows that share the winning view and claim",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    model = _resolve_model(args.engine, args.model)
    record_out_dir = args.out_dir.resolve()
    result = run_reconcile(
        args.outputs,
        engine=args.engine,
        model=model,
        effort=args.effort,
        use_llm=not args.no_llm,
        near_leaf=args.near_leaf,
        qualifier_experiment=args.qualifier_experiment,
        context=RecordingContext(record_out_dir.name or "reconcile", record_out_dir.parent / "work" / record_out_dir.name / "model-records", "reconcile", input_files=tuple(args.outputs), upstream_lineage=tuple(str(p) for p in args.outputs)),
    )
    written = write_outputs(result, args.out_dir, args.outputs)

    action_counts: Counter[str] = Counter()
    for decision in result.decisions:
        for action in decision.per_row_action.values():
            action_counts[action] += 1
    outcomes = conflict_outcomes(result.decisions)
    print(
        f"reconcile: {result.input_row_count} -> {result.output_row_count} rows; "
        f"{result.multi_row_key_count} multi-row keys "
        f"({result.same_view_key_count} same-view, {result.conflicting_key_count} conflicting); "
        f"{action_counts.get(ACTION_MERGED, 0)} merged; conflicts: "
        + ", ".join(f"{count} {label.replace('_', ' ')}" for label, count in outcomes.items())
    )
    if result.near_leaf is not None:
        nl = result.near_leaf
        print(
            f"  near-leaf: {nl.candidate_count} candidate pairs, {nl.cluster_count} clusters; "
            f"{nl.merged_count} merged, {nl.superseded_count} superseded, "
            f"{nl.kept_count} kept, {nl.needs_human_count} needs_human clusters"
        )
    for label, path in written.items():
        print(f"  {label}: {path}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
