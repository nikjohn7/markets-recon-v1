"""Build source contract records from live stage data, before display projection."""
from __future__ import annotations

from collections import Counter
from dataclasses import replace
from datetime import date
import hashlib
import re

from . import results as rc
from .commentary import PDF_READ_MARKER, display_locator
from .confidence import ConfidenceResult, find_text_quote, snapshot_read_quality
from .pagecheck import SegmentCheck
from .schemas import CandidateCall, CheckVerdict
from .ingest import IngestedSource, date_provenance
from .normalize import normalize_firm
from .source_records import SourceRecords, SourceRow


def iso_date(text: str) -> str | None:
    """Parse a source-stage day-first date once, rejecting impossible dates."""
    match = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", text.strip())
    if match:
        try:
            return date(int(match[3]), int(match[2]), int(match[1])).isoformat()
        except ValueError:
            pass
    return None


def group_input_date(text: str) -> str | None:
    """Preserve legacy date tokens on failed source metadata, as valid dates."""
    parsed = [value for match in re.finditer(r"\b\d{1,2}/\d{1,2}/\d{4}\b", text)
              if (value := iso_date(match.group(0))) is not None]
    return max(parsed, default=None)


def document_for_ingested(ingested: IngestedSource, group_id: str | None = None) -> rc.DocumentVersion:
    """Bind an ingested source to hashes of the actual submitted files."""
    source = ingested.source
    primary = (ingested.snapshot_text_path.parent / "snapshot.html"
               if source.source_type == "html" else ingested.native_source_path)
    source_hash = hashlib.sha256(primary.read_bytes()).hexdigest()
    pdf = ingested.pdf_native_path
    if source.source_type == "pdf" or ingested.printed_pdf:
        pdf = ingested.native_source_path
    pdf_hash = hashlib.sha256(pdf.read_bytes()).hexdigest() if pdf is not None else None
    identifier = rc.document_version_id(source.source_id, source_hash, pdf_hash)
    parsed = iso_date(source.date)
    return rc.DocumentVersion(
        identifier, source.source_id, source.firm, normalize_firm(source.firm), source.source,
        source.url, source.source_type, source.date, parsed,
        date_provenance(source.source_type) if source.date else "", group_id, source_hash, pdf_hash,
        ingested.pdf_page_count if ingested.pdf_native_path else ingested.page_count if pdf else None,
        tuple(ingested.flagged_pages),
        tuple(ingested.pdf_scrambled_pages if ingested.pdf_native_path else ingested.scrambled_pages),
        tuple(ingested.pdf_ocr_pages if ingested.pdf_native_path else ingested.ocr_pages),
    )


class CandidateFactory:
    """Assign stable occurrence numbers in extraction order."""

    def __init__(self) -> None:
        self._counts: Counter[tuple] = Counter()

    def create(self, candidate: CandidateCall, document: rc.DocumentVersion,
               chunk: rc.ChunkRef, processing_id: str,
               model_record: rc.ModelRecordRef | None = None) -> rc.Candidate:
        key = (document.document_version_id, chunk.chunk_id, candidate.sub_asset_class,
               candidate.view, tuple(rc.normalized_spans(candidate.evidence_spans)))
        occurrence = self._counts[key]
        self._counts[key] += 1
        identifier = rc.candidate_id(document.document_version_id, chunk.chunk_id,
                                     candidate.sub_asset_class, candidate.view,
                                     candidate.evidence_spans, occurrence)
        if candidate.candidate_id is not None and (candidate.candidate_id != identifier or candidate.candidate_occurrence != occurrence):
            raise ValueError("source candidate identity differs from extraction")
        return rc.Candidate(
            identifier, document.document_version_id, chunk, occurrence,
            candidate.sub_asset_raw, candidate.sub_asset_class, candidate.taxonomy_match,
            candidate.view, candidate.call_language, candidate.evidence_kind,
            candidate.evidence_spans, candidate.locator, candidate.cited_pages,
            candidate.region_label, candidate.region_specific, candidate.reasoning,
            candidate.conflict, candidate.basis, candidate.delta_value, candidate.delta_unit,
            processing_id, model_record, None,
            scope=candidate.scope, horizon=candidate.horizon, qualifiers=candidate.qualifiers,
        )


def validated_record(candidate: rc.Candidate, document: rc.DocumentVersion,
                     scored: ConfidenceResult, verdict: CheckVerdict | None,
                     snapshot: str, page_count: int | None,
                     checker_record: rc.ModelRecordRef | None = None,
                     processing_id: str | None = None,
                     ) -> tuple[rc.ValidatedCall, rc.Passage]:
    """Capture the score and checker facts at validation, before page checking."""
    call_id = rc.call_id(candidate.candidate_id)
    if scored.call_id is not None and scored.call_id != call_id:
        raise ValueError("source call identity differs from validation")
    passage_id = rc.passage_id(candidate.candidate_id)
    status = scored.checker_status
    checker = rc.CheckerFields(
        status, verdict.supports_view if verdict and status in ("confirmed", "unclear") else None,
        verdict.forward_looking if verdict and status in ("confirmed", "unclear") else None,
        verdict.asset_match if verdict and status in ("confirmed", "unclear") else None,
        scored.checker_strength or None, verdict.note if verdict else "", checker_record,
    )
    review = rc.derive_call_review_status(confidence=scored.confidence, conflict=candidate.conflict,
                                          view=candidate.view, checker_status=status,
                                          checker_unclear_fields=checker.unclear_fields)
    if review != scored.review_flag:
        raise ValueError("source score review status disagrees with contract")
    call = rc.ValidatedCall(
        call_id, candidate.candidate_id, passage_id, scored.confidence, scored.band,
        review, scored.call_language, snapshot_read_quality(snapshot, page_count=page_count),
        scored.evidence_check.degraded, scored.evidence_check.visual_unverified_by_text,
        (), processing_id or candidate.processing_id,
        review_policy=rc.UNCERTAIN_REVIEW_POLICY if candidate.view == "UNCERTAIN" else None,
    )
    caps = rc.derive_score_caps(candidate=candidate, call=call, checker=checker)
    call = replace(call, score_caps=tuple(sorted(caps)))
    origin = "pdf" if candidate.chunk.kind == "paired_pdf_pages" else "markdown"
    before = display_locator(candidate.locator_text)
    if origin == "pdf":
        before = f"{before} {PDF_READ_MARKER}".strip()
    char_span = None
    if origin == "markdown" and scored.evidence_check.quote_match == "exact" and candidate.evidence_kind == "prose":
        cursor, end = 0, len(snapshot)
        if scored.candidate.paragraph_chunk:
            cursor, end = candidate.chunk.char_start, candidate.chunk.char_end
        start = None
        find = find_text_quote if scored.candidate.paragraph_chunk else str.find
        for raw in candidate.evidence_spans:
            span = raw.strip()
            index = find(snapshot, span, cursor, end)
            if index < 0:
                start = None
                break
            start = index if start is None else start
            cursor = index + len(span)
        if start is not None and cursor > start:
            char_span = rc.CharSpan(start, cursor)
    passage = rc.Passage(
        passage_id, call_id, document.document_version_id, document.title,
        rc.evidence_key(document.source_sha256, document.pdf_sha256, candidate.evidence_spans),
        candidate.evidence_kind, candidate.evidence_spans, candidate.reasoning,
        rc.Locator(candidate.cited_pages, candidate.cited_pages, (), candidate.region_label,
                   char_span, before, before),
        "unverified", "not_checked", origin, scored.evidence_check.quote_match or "none", checker,
    )
    return call, passage


def checked_passage(passage: rc.Passage, check: SegmentCheck, before: str | None = None) -> rc.Passage:
    """Apply a page-check result without reading the rendered locator."""
    outcome = check.outcome
    if outcome in ("pdf_read", "no_pdf"):
        pages, basis = passage.locator.cited_pages, "pdf_read" if outcome == "pdf_read" else "unverified"
    elif outcome == "not_found" and check.cited:
        pages, basis = check.cited, "unverified"
    elif outcome in ("confirmed", "corrected", "added"):
        pages, basis = check.found, "columns" if check.by_columns else "whole_page"
    else:
        pages, basis = (), outcome
    locator = replace(passage.locator, pages=pages, found_pages=check.found, display=check.locator,
                      display_before_check=passage.locator.display_before_check if before is None else before)
    return replace(passage, locator=locator, page_outcome=outcome, match_basis=basis)


def chunk_reference(candidate: CandidateCall) -> rc.ChunkRef:
    """Use ingest metadata; old injected fixtures may have only a chunk token."""
    kind = candidate.chunk_kind
    pages, start, end = candidate.chunk_pages, candidate.chunk_char_start, candidate.chunk_char_end
    if kind is None:
        match = re.fullmatch(r"(pdf:)?p(\d+)-(\d+)", candidate.chunk_id)
        chars = re.fullmatch(r"char:(\d+)-(\d+)", candidate.chunk_id)
        if match:
            kind = "paired_pdf_pages" if match[1] else "native_pdf_pages"
            pages = tuple(range(int(match[2]), int(match[3]) + 1))
        elif chars:
            kind, start, end = "text_chars", int(chars[1]), int(chars[2])
        else:
            raise ValueError("source candidate has no structured chunk metadata")
    return rc.ChunkRef(candidate.chunk_id, kind, pages, start, end)


def source_records_from_assembly(*, processing: rc.ProcessingRef,
        documents: dict[str, rc.DocumentVersion], candidates: list[CandidateCall],
        scored_calls: tuple[ConfidenceResult, ...], verdicts: dict[int, CheckVerdict],
        snapshots: dict, page_counts: dict, decisions: tuple, survivors: tuple,
        failures: list, checks: dict[int, tuple[SegmentCheck, str]],
        stage_processing: dict[str, rc.ProcessingRef] | None = None,
        source_infos: dict | None = None, segment_locators: dict[int, str] | None = None,
        visual_attempts: dict[int, tuple[str, int] | None] | None = None,
        checker_attempts: dict[str, tuple[str, int] | None] | None = None,
        group_map: dict[str, str] | None = None,
        validated_qualifiers: tuple[rc.ValidatedQualifier, ...] = (),
        row_qualifiers: tuple[tuple[rc.ValidatedQualifier, ...], ...] = (),
        ambiguous_qualifier_rows: frozenset[int] = frozenset()) -> SourceRecords:
    """Materialize stage facts captured before the legacy rows are rendered."""
    from .assemble import _Selected, validation_key

    stage_processing = stage_processing or {"extraction": processing, "validation": processing,
                                             "assembly": processing, "shared_evidence": processing}
    factory = CandidateFactory()
    records = [factory.create(candidate, documents[candidate.source_id], chunk_reference(candidate), processing.processing_id,
                              rc.ModelRecordRef(*candidate.model_attempt) if candidate.model_attempt else None)
               for candidate in candidates]
    records = [replace(record, visual_verifier_record=rc.ModelRecordRef(*attempt) if attempt else None)
               for candidate, record in zip(candidates, records)
               for attempt in [(visual_attempts or {}).get(id(candidate))]]
    record_by_object = {id(candidate): record for candidate, record in zip(candidates, records)}
    index_by_object = {id(candidate): index for index, candidate in enumerate(candidates)}
    calls_by_object = {}
    passages_by_object = {}
    for scored in scored_calls:
        candidate = scored.candidate
        key = id(candidate)
        record = record_by_object[key]
        verdict = verdicts.get(index_by_object[key])
        attempt = (verdict.model_attempt if verdict and verdict.model_attempt else
                   (checker_attempts or {}).get(candidate.source_id))
        checker_ref = rc.ModelRecordRef(*attempt) if attempt else None
        call, passage = validated_record(record, documents[candidate.source_id], scored,
            verdict, snapshots.get((candidate.source_id, candidate.chunk_id), ""),
            page_counts.get(validation_key(candidate)), checker_ref, stage_processing["validation"].processing_id)
        if key in checks:
            passage = checked_passage(passage, *checks[key])
        elif segment_locators is not None and key in segment_locators:
            before = segment_locators[key]
            passage = replace(passage, locator=replace(passage.locator, display_before_check=before, display=before))
        calls_by_object[key], passages_by_object[key] = call, passage

    def member(role, item):
        selected = item if isinstance(item, _Selected) else None
        scored = selected.scored if selected else item
        candidate = scored.candidate
        ids = [calls_by_object[id(candidate)].call_id]
        if selected:
            ids.extend(calls_by_object[id(retained.scored.candidate)].call_id for retained in selected.merged_evidence)
        document = documents[candidate.source_id]
        source = selected.display_source if selected else None
        return rc.DecisionMember(role, ids[0], tuple(ids), candidate.sub_asset_class, candidate.view,
            scored.confidence, scored.band, candidate.basis, source.firm if source else document.firm,
            source.source if source else document.title, source.date if source else document.date_text)

    decision_records = []
    for event in decisions:
        members = tuple(member(role, item) for role, item in event.members)
        stage = "shared_evidence" if event.kind.startswith("assembly_shared_evidence") else "assembly"
        identifier = rc.decision_id(stage, event.kind, [(m.role, m.call_ids) for m in members],
                                    verdict="", rule="", canonical_leaf=None)
        decision_records.append(rc.Decision(identifier, stage, event.kind, members, "", "", "",
                                             event.reason, None, (), "", stage_processing[stage].processing_id,
                                             rc.ModelRecordRef(*event.model_attempt) if event.model_attempt else None))

    rows = []
    for row_index, selected in enumerate(survivors):
        held = [calls_by_object[id(selected.scored.candidate)].call_id]
        held.extend(calls_by_object[id(x.scored.candidate)].call_id for x in selected.merged_evidence)
        linked = [decision for decision in decision_records
                  if any(set(m.call_ids) & set(held) and m.role not in ("dropped", "dropped_unresolved", "challenger", "arbitrated_out")
                         for m in decision.members)]
        displaced = []
        for decision in linked:
            if decision.kind in ("assembly_arbiter", "assembly_stated_over_implied"):
                displaced.extend(cid for m in decision.members if m.role in ("arbitrated_out", "challenger") for cid in m.call_ids)
        reasons = []
        def add(code, passage_id=None, decision_id=None):
            definition = rc.REVIEW_REASONS[code]
            reasons.append(rc.ReviewReason(code, definition.severity, definition.stage,
                "passage" if passage_id else "result", passage_id, decision_id, ""))
        for position, item in enumerate([selected.scored, *(x.scored for x in selected.merged_evidence)]):
            key = id(item.candidate)
            passage, call = passages_by_object[key], calls_by_object[key]
            for code in rc.required_call_reasons(candidate=record_by_object[key], call=call, passage=passage):
                add(code, passage.passage_id if position else None)
            verdict = verdicts.get(index_by_object[key])
            if item.checker_status == "confirmed" and verdict is not None and not verdict.evidence_strength:
                add("checker_strength_missing", passage.passage_id if position else None)
        for decision in linked:
            codes = {"assembly_arbiter": "arbiter_resolved", "assembly_stated_over_implied": "implied_challenge",
                     "assembly_sibling_tripwire": "sibling_opposite_views",
                     "assembly_shared_evidence_failed": "shared_evidence_unranked"}
            if decision.kind in codes:
                add(codes[decision.kind], decision_id=decision.decision_id)
            elif decision.kind == "assembly_shared_evidence":
                others = [m for m in decision.members if not set(m.call_ids) & set(held)]
                if any(m.role == "kept" for m in others):
                    add("shared_evidence_kept_separate", decision_id=decision.decision_id)
                if any(m.role == "dropped" for m in others):
                    add("shared_evidence_most_compelling", decision_id=decision.decision_id)
        if row_index in ambiguous_qualifier_rows:
            add("qualifier_attachment_ambiguous")
        group = (group_map or {}).get(selected.scored.candidate.source_id)
        group_dates = []
        for sid, info in (source_infos or {}).items():
            if group is not None and (group_map or {}).get(sid) == group:
                parsed = documents[sid].date_iso if sid in documents else group_input_date(info.date)
                if parsed is not None:
                    group_dates.append(parsed)
        rows.append(SourceRow(held[0], tuple(held), tuple(dict.fromkeys(displaced)),
                              tuple(d.decision_id for d in linked), tuple(reasons),
                              max(group_dates, default=None),
                              row_qualifiers[row_index] if row_qualifiers else ()))

    occurrences = Counter()
    failure_records = []
    for failure in failures:
        candidate = failure.candidate_ref
        record = record_by_object.get(id(candidate)) if candidate else None
        call = calls_by_object.get(id(candidate)) if candidate else None
        document = documents.get(failure.source_id)
        source_info = (source_infos or {}).get(failure.source_id)
        code = failure.reason_code
        decision_kinds = {
            "duplicate_same_view": ("assembly_same_view", "assembly_stated_over_implied"),
            "implied_challenges_stated": ("assembly_stated_over_implied",),
            "arbitrated_out": ("assembly_arbiter",), "unresolved_conflict": ("assembly_unresolved",),
            "duplicate_cross_leaf": ("assembly_cross_leaf",),
            "shared_evidence_weaker_fit": ("assembly_shared_evidence",),
        }.get(code, ())
        related_decision = next((d.decision_id for d in decision_records if call and d.kind in decision_kinds
            and any(call.call_id in member.call_ids for member in d.members)), None)
        stage = rc.FAILURE_STAGES[code]
        scope = "chunk" if code in rc._CHUNK_FAILURES else "document" if code in rc._DOCUMENT_FAILURES else "candidate"
        key = (code, stage, failure.source_id, failure.chunk_id, record.candidate_id if record else None, related_decision)
        occurrence = occurrences[key]
        occurrences[key] += 1
        identifier = rc.failure_id(code, stage, failure.source_id, failure.chunk_id,
            candidate=record.candidate_id if record else None, decision=related_decision, occurrence=occurrence)
        failure_records.append(rc.Failure(identifier, code, stage, scope, occurrence, failure.source_id,
            document.firm if document else source_info.firm if source_info else "",
            document.title if document else source_info.source if source_info else failure.source_id, failure.sub_asset_class,
            failure.view or None, document.document_version_id if document else None, failure.chunk_id,
            record.candidate_id if record else None, call.call_id if call else None, None, False,
            related_decision, failure.message, failure.checker_strength or None,
            qualifiers=failure.qualifiers, rejected_qualifier=failure.rejected_qualifier))
    # Page-checked passages follow audit order; other validated calls follow extraction order.
    ordered_objects = [*checks, *(id(c) for c in candidates if id(c) not in checks)]
    passages = tuple(passages_by_object[key] for key in ordered_objects if key in passages_by_object)
    unique_processing = {item.processing_id: item for item in stage_processing.values()}
    return SourceRecords(tuple(unique_processing.values()), tuple(documents.values()), tuple(records),
                         tuple(calls_by_object[id(c)] for c in candidates if id(c) in calls_by_object),
                         passages, tuple(decision_records), tuple(failure_records), tuple(rows),
                         validated_qualifiers)
