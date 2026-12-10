"""Typed, non-authoritative source-stage interchange for reconciliation."""
from __future__ import annotations

from dataclasses import dataclass, field
import json

from . import results as rc


@dataclass(frozen=True, slots=True)
class SourceRow:
    primary_call_id: rc.CallId
    contributing_call_ids: tuple[rc.CallId, ...]
    displaced_call_ids: tuple[rc.CallId, ...]
    decision_ids: tuple[rc.DecisionId, ...]
    review_reasons: tuple[rc.ReviewReason, ...]
    # Source-stage recency for a companion group, including a failed member
    # that has no document version. Internal only; never a second final call.
    group_date_iso: rc.IsoDate | None = None
    qualifiers: tuple[rc.ValidatedQualifier, ...] = field(default=(), metadata={"omit_if_empty": True})


@dataclass(frozen=True, slots=True)
class SourceRecords:
    processing: tuple[rc.ProcessingRef, ...]
    documents: tuple[rc.DocumentVersion, ...]
    candidates: tuple[rc.Candidate, ...]
    validated_calls: tuple[rc.ValidatedCall, ...]
    passages: tuple[rc.Passage, ...]
    decisions: tuple[rc.Decision, ...]
    failures: tuple[rc.Failure, ...]
    rows: tuple[SourceRow, ...]
    validated_qualifiers: tuple[rc.ValidatedQualifier, ...] = field(default=(), metadata={"omit_if_empty": True})


def parse_source_records(text: str) -> SourceRecords:
    """Decode the interchange with the same strict rules as results.json."""
    try:
        payload = json.loads(text, object_pairs_hook=rc._no_duplicate_keys,
                             parse_constant=rc._reject_constant)
    except json.JSONDecodeError as exc:
        raise rc.ResultsValidationError([f"not valid JSON at line {exc.lineno}"]) from None
    return rc.decode(SourceRecords, payload)


def source_records_json(records: SourceRecords) -> str:
    return json.dumps(rc.to_plain(records), indent=2, sort_keys=True,
                      ensure_ascii=False, allow_nan=False) + "\n"
