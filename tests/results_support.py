"""Test support for the results contract: a JSON Schema evaluator and a synthetic file.

Every value in the synthetic file is invented; nothing is client data.

`jsonschema` is not a project dependency, and adding one needs a recorded decision.
The evaluator covers the keywords and anchored regex forms in `results_schema.json`,
not arbitrary JSON Schema or ECMAScript regexes. Unsupported keywords and unanchored
patterns fail visibly, so the committed schema is exercised rather than only stored.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import replace
import hashlib
import math
import re
from typing import Any

from marketsrecon import results as rc
from marketsrecon.confidence import effective_call_language, score_band
from marketsrecon.normalize import normalize_firm
from marketsrecon.taxonomy import load_taxonomy

_KEYWORDS = frozenset({
    "$schema", "$id", "title", "description", "$ref", "$defs", "type", "enum", "required", "properties",
    "additionalProperties", "items", "anyOf", "if", "else", "pattern", "minimum", "maximum",
})
_TYPES = {
    "object": lambda value: isinstance(value, dict),
    "array": lambda value: isinstance(value, list),
    "string": lambda value: isinstance(value, str),
    "boolean": lambda value: isinstance(value, bool),
    "null": lambda value: value is None,
    "integer": lambda value: not isinstance(value, bool) and (isinstance(value, int) or (isinstance(value, float) and math.isfinite(value) and value.is_integer())),
    "number": lambda value: isinstance(value, (int, float)) and not isinstance(value, bool),
}


def json_schema_errors(schema: dict[str, Any], value: Any) -> list[str]:
    """Errors name paths and keywords, never values."""
    return _errors(schema, value, "$", schema)


def _errors(schema: dict[str, Any], value: Any, path: str, root: dict[str, Any]) -> list[str]:
    unknown = set(schema) - _KEYWORDS
    if unknown:
        raise ValueError(f"unsupported schema keywords: {sorted(unknown)}")
    if "$ref" in schema:
        name = schema["$ref"].removeprefix("#/$defs/")
        return _errors(root["$defs"][name], value, path, root)
    if "anyOf" in schema:
        if any(not _errors(option, value, path, root) for option in schema["anyOf"]):
            return []
        return [f"{path}: matches no allowed form"]
    if "type" in schema and not _TYPES[schema["type"]](value):
        return [f"{path}: wrong type"]
    errors: list[str] = []
    if "if" in schema and _errors(schema["if"], value, path, root):
        errors.extend(_errors(schema.get("else", {}), value, path, root))
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: not an allowed value")
    if "pattern" in schema and isinstance(value, str):
        pattern = schema["pattern"]
        # This schema uses only anchored patterns. ECMAScript's $ does not
        # match before a final newline as Python's re.search would.
        if not pattern.startswith("^") or not pattern.endswith("$"):
            raise ValueError("only anchored schema patterns are supported")
        if not re.fullmatch(pattern, value, flags=re.ASCII):
            errors.append(f"{path}: does not match its pattern")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: below the minimum")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: above the maximum")
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        for name in schema.get("required", ()):
            if name not in value:
                errors.append(f"{path}: missing {name}")
        extra = schema.get("additionalProperties", True)
        for name, item in value.items():
            if name in properties:
                errors.extend(_errors(properties[name], item, f"{path}.{name}", root))
            elif extra is False:
                errors.append(f"{path}: unknown property {name}")
            elif isinstance(extra, dict):
                errors.extend(_errors(extra, item, f"{path}.{name}", root))
    if isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            errors.extend(_errors(schema["items"], item, f"{path}[{index}]", root))
    return errors


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _chunk(chunk_id: str) -> rc.ChunkRef:
    paired = re.fullmatch(r"pdf:p(\d+)-(\d+)", chunk_id)
    if paired:
        return rc.ChunkRef(chunk_id, "paired_pdf_pages", tuple(range(int(paired.group(1)), int(paired.group(2)) + 1)), None, None)
    native = re.fullmatch(r"p(\d+)-(\d+)", chunk_id)
    if native:
        return rc.ChunkRef(chunk_id, "native_pdf_pages", tuple(range(int(native.group(1)), int(native.group(2)) + 1)), None, None)
    text = re.fullmatch(r"char:(\d+)-(\d+)", chunk_id)
    return rc.ChunkRef(chunk_id, "text_chars", (), int(text.group(1)), int(text.group(2)))


class SyntheticBuilder:
    """Builds consistent records so a test can break exactly one rule."""

    def __init__(self) -> None:
        self.taxonomy = load_taxonomy()
        settings = (rc.ModelSetting("analyze", "engine", "model", "high"),)
        prompts = {"analyze_chunk.md": _sha("prompt")}
        reference = rc.processing_id("extraction", "commit", True, _sha("code"), _sha("taxonomy"), prompts, settings)
        self.processing = rc.ProcessingRef(reference, "extraction", "commit", True, _sha("code"), _sha("taxonomy"), prompts, settings)
        self.documents: dict[str, rc.DocumentVersion] = {}
        self.candidates: list[rc.Candidate] = []
        self.calls: list[rc.ValidatedCall] = []
        self.passages: list[rc.Passage] = []
        self.decisions: list[rc.Decision] = []
        self.results: list[rc.AuthoritativeResult] = []
        self.failures: list[rc.Failure] = []
        self._identities: Counter = Counter()

    def document(self, key: str, firm: str, *, pdf: bool = True, native_pdf: bool = False, group: str | None = None) -> rc.DocumentVersion:
        source_sha = _sha(f"{key} source")
        pdf_sha = source_sha if native_pdf else (_sha(f"{key} pdf") if pdf else None)
        source_id = f"{key}-source"
        document = rc.DocumentVersion(
            document_version_id=rc.document_version_id(source_id, source_sha, pdf_sha), source_id=source_id, firm=firm,
            firm_key=normalize_firm(firm), title=f"{key} title", url=f"https://example.test/{key}",
            source_type="pdf" if native_pdf else "md", date_text="06/10/2026", date_iso="2026-10-06", date_from="md_text",
            group_id=group, source_sha256=source_sha, pdf_sha256=pdf_sha, pdf_page_count=20 if pdf or native_pdf else None,
            flagged_pages=(4, 5) if pdf and not native_pdf else (), scrambled_pages=(), ocr_pages=(),
        )
        self.documents[key] = document
        return document

    def _document_of(self, candidate: rc.Candidate) -> rc.DocumentVersion:
        return next(item for item in self.documents.values() if item.document_version_id == candidate.document_version_id)

    def _candidate_of(self, call: rc.ValidatedCall) -> rc.Candidate:
        return next(item for item in self.candidates if item.candidate_id == call.candidate_id)

    def candidate(
        self, document: rc.DocumentVersion, leaf: str, view: str, quote: str, *, chunk_id: str = "char:0-8000",
        locator: str = "p.3", cited: tuple[int, ...] = (3,), region: str = "", specific: bool | None = None,
        basis: str = "stated", kind: str = "prose", conflict: bool = False, language: str = "explicit_stance",
        taxonomy_match: str = "exact", verifier_record: rc.ModelRecordRef | None = None,
    ) -> rc.Candidate:
        identity = (document.document_version_id, chunk_id, leaf, view, quote)
        occurrence = self._identities[identity]
        self._identities[identity] += 1
        candidate = rc.Candidate(
            candidate_id=rc.candidate_id(document.document_version_id, chunk_id, leaf, view, (quote,), occurrence),
            document_version_id=document.document_version_id, chunk=_chunk(chunk_id), occurrence=occurrence, sub_asset_raw=leaf,
            sub_asset_class=leaf, taxonomy_match=taxonomy_match, view=view, call_language=language, evidence_kind=kind,
            evidence_spans=(quote,), locator_text=locator, cited_pages=cited, region_label=region,
            region_specific=kind != "prose" if specific is None else specific, reasoning=f"why {quote}", conflict=conflict,
            basis=basis, delta_value=30.0 if basis == "forecast_delta" else None, delta_unit="bp" if basis == "forecast_delta" else None,
            processing_id=self.processing.processing_id, model_record=rc.ModelRecordRef("attempt", 1), visual_verifier_record=verifier_record,
        )
        self.candidates.append(candidate)
        return candidate

    def call(
        self, document: rc.DocumentVersion, leaf: str, view: str, quote: str, *, confidence: int = 90, match_basis: str = "whole_page",
        outcome: str = "confirmed", pages: tuple[int, ...] = (3,), found: tuple[int, ...] = (3,), checker_status: str = "confirmed",
        strength: str | None = "decisive", tier: str = "exact", degraded: bool = False, visual: bool = False,
        checker_answers: tuple[str, str, str] | None = None, **candidate_fields: Any,
    ) -> rc.ValidatedCall:
        candidate = self.candidate(document, leaf, view, quote, **candidate_fields)
        identifier = candidate.candidate_id
        answers = checker_answers or {"confirmed": ("pass", "pass", "pass"), "unclear": ("unclear", "pass", "pass")}.get(checker_status, (None, None, None))
        checker = rc.CheckerFields(checker_status, *answers, strength if answers[0] else None, "", None)
        draft = rc.ValidatedCall(
            call_id=rc.call_id(identifier), candidate_id=identifier, passage_id=rc.passage_id(identifier), confidence=confidence,
            band=score_band(confidence), review_status="none", effective_call_language=effective_call_language(candidate)[0],
            read_quality_ok=True, evidence_degraded=degraded, visual_unverified_by_text=visual, score_caps=(),
            processing_id=self.processing.processing_id,
            review_policy=rc.UNCERTAIN_REVIEW_POLICY if view == "UNCERTAIN" else None,
        )
        caps = rc.derive_score_caps(candidate=candidate, call=draft, checker=checker)
        score = min(confidence, 74) if caps else confidence
        call = replace(
            draft, confidence=score, band=score_band(score), score_caps=tuple(sorted(caps)),
            review_status=rc.derive_call_review_status(
                confidence=score, conflict=candidate.conflict, view=view, checker_status=checker_status,
                checker_unclear_fields=checker.unclear_fields,
            ),
        )
        self.calls.append(call)
        self.passages.append(rc.Passage(
            passage_id=call.passage_id, call_id=call.call_id, document_version_id=document.document_version_id,
            source_title=document.title, evidence_key=rc.evidence_key(document.source_sha256, document.pdf_sha256, candidate.evidence_spans),
            evidence_kind=candidate.evidence_kind, spans=candidate.evidence_spans, reasoning=candidate.reasoning,
            locator=rc.Locator(cited_pages=candidate.cited_pages, pages=pages, found_pages=found, region_label=candidate.region_label,
                               char_span=None, display_before_check=candidate.locator_text, display=candidate.locator_text),
            match_basis=match_basis, page_outcome=outcome, evidence_origin="pdf" if candidate.chunk.kind == "paired_pdf_pages" else "markdown",
            quote_match=tier, checker=checker,
        ))
        return call

    def member(self, call: rc.ValidatedCall, role: str, *, extra: tuple[rc.ValidatedCall, ...] = ()) -> rc.DecisionMember:
        candidate = self._candidate_of(call)
        document = self._document_of(candidate)
        return rc.DecisionMember(
            role, call.call_id, (call.call_id, *(item.call_id for item in extra)), candidate.sub_asset_class, candidate.view,
            call.confidence, call.band, candidate.basis, document.firm, document.title, document.date_text,
        )

    def decision(self, stage: str, kind: str, members: list[rc.DecisionMember], *, verdict: str = "", rule: str = "",
                 canonical: str | None = None, reason: str = "model wording") -> rc.Decision:
        identifier = rc.decision_id(stage, kind, [(m.role, m.call_ids) for m in members], verdict=verdict, rule=rule, canonical_leaf=canonical)
        near_leaf = kind.startswith("reconcile_near_leaf")
        decision = rc.Decision(identifier, stage, kind, tuple(members), verdict, rule, "", reason, canonical,
                               ("structural",) if near_leaf else (), "0.5000" if near_leaf else "", self.processing.processing_id, None)
        self.decisions.append(decision)
        return decision

    def reason(self, code: str, *, passage: str | None = None, decision: rc.Decision | None = None) -> rc.ReviewReason:
        entry = rc.REVIEW_REASONS[code]
        return rc.ReviewReason(code, entry.severity, entry.stage, "passage" if passage else "result", passage,
                               decision.decision_id if decision else None, "")

    def result(
        self, firm: str, leaf: str, view: str, contributing: list[rc.ValidatedCall], *, displaced: tuple[rc.ValidatedCall, ...] = (),
        decisions: tuple[rc.Decision, ...] = (), reasons: tuple[rc.ReviewReason, ...] = (), unresolved: tuple[rc.Decision, ...] = (),
    ) -> rc.AuthoritativeResult:
        """Each contributing call's fact reasons are added automatically, once."""
        passages = {item.passage_id: item for item in self.passages}
        primary = contributing[0]
        all_reasons = list(reasons)
        for call in contributing:
            candidate = self._candidate_of(call)
            for code in rc.required_call_reasons(candidate=candidate, call=call, passage=passages[call.passage_id]):
                addition = self.reason(code, passage=None if call is primary else call.passage_id)
                if addition not in all_reasons:
                    all_reasons.append(addition)
        ids = tuple(item.call_id for item in contributing)
        pids = tuple(item.passage_id for item in contributing)
        primary_passage = passages[primary.passage_id]
        locked = self.taxonomy.output_fields_for(leaf)
        result = rc.AuthoritativeResult(
            result_id=rc.result_id(normalize_firm(firm), leaf, view, ids), result_version="ver_" + "0" * 32,
            output_ordinal=len(self.results), firm=firm, firm_key=normalize_firm(firm), sub_asset_class=leaf,
            asset_class_category=locked["Asset Class Category"], canva_groupings=locked["Canva Groupings"], asset_class=locked["Asset Class"],
            view=view, confidence=primary.confidence, band=primary.band, basis=self._candidate_of(primary).basis,
            checker_strength=primary_passage.checker.evidence_strength, call_language=primary.effective_call_language,
            quote_match=primary_passage.quote_match, review_status=rc.derive_review_status(all_reasons), review_reasons=tuple(all_reasons),
            resolution=rc.Resolution("unresolved" if unresolved else "resolved", tuple(item.decision_id for item in unresolved)),
            passage_ids=pids, evidence_origin=rc.derive_row_origin(passages[item].evidence_origin for item in pids),
            lineage=rc.Lineage(primary.call_id, ids, tuple(item.call_id for item in displaced), tuple(item.decision_id for item in decisions),
                               (self.processing.processing_id,)),
            decision_ref=None,
            display=rc.ResultDisplay("06/10/2026", "title", "https://example.test", "why", "quote", "p.3", "", "why Evidence: quote."),
        )
        self.results.append(result)
        return result

    def failure(self, code: str, *, document: rc.DocumentVersion | None, chunk_id: str = "", call: rc.ValidatedCall | None = None,
                candidate: rc.Candidate | None = None, related: rc.AuthoritativeResult | None = None,
                decision: rc.Decision | None = None, source_ref: str | None = None) -> rc.Failure:
        record = candidate if candidate else self._candidate_of(call) if call else None
        reference = source_ref or (document.source_id if document else "unreadable-source")
        decision_identifier = decision.decision_id if decision else None
        stage = rc.FAILURE_STAGES[code]
        scope = "chunk" if code in rc._CHUNK_FAILURES else "document" if code in rc._DOCUMENT_FAILURES else "candidate"
        failure = rc.Failure(
            failure_id=rc.failure_id(code, stage, reference, chunk_id, candidate=record.candidate_id if record else None,
                                     decision=decision_identifier, occurrence=0),
            reason_code=code, stage=stage, scope=scope, occurrence=0, source_ref=reference, firm=document.firm if document else "",
            source_display=document.title if document else reference, sub_asset_class=record.sub_asset_class if record else "",
            view=record.view if record else None, document_version_id=document.document_version_id if document else None,
            chunk_id=chunk_id, candidate_id=record.candidate_id if record else None, call_id=call.call_id if call else None,
            related_result_id=related.result_id if related else None, evidence_retained=False, decision_id=decision_identifier,
            message="invented message", checker_strength=None,
        )
        self.failures.append(failure)
        return failure

    def finish(self) -> rc.ResultsFile:
        documents = tuple(self.documents.values())
        kept = {call for result in self.results for call in result.lineage.contributing_call_ids}
        failures = tuple(replace(item, evidence_retained=bool(item.call_id and item.call_id in kept)) for item in self.failures)
        file = rc.ResultsFile(
            schema_version="1.0", id_scheme="content-sha256-v1", content_sha256="0" * 64,
            batch=rc.Batch(rc.batch_id("synthetic", [d.document_version_id for d in documents]), "synthetic", "2026-10-31T00:00:00Z"),
            processing=(self.processing,), documents=documents, candidates=tuple(self.candidates), validated_calls=tuple(self.calls),
            passages=tuple(self.passages), decisions=tuple(self.decisions), results=tuple(self.results), failures=failures,
        )
        return refreshed(file)


def synthetic_results(*, historical: bool = False) -> rc.ResultsFile:
    """Invented decision and evidence shapes, with repeated pairs only in the historical variant."""
    build = SyntheticBuilder()
    alpha_one = build.document("alpha-one", "Alpha Asset Management")
    alpha_two = build.document("alpha-two", "Alpha Asset Management")
    beta = build.document("beta", "Beta Partners", pdf=False)
    gamma = build.document("gamma", "Gamma Capital")
    GAMMA = "Gamma Capital"
    ALPHA = "Alpha Asset Management"
    EM = "Emerging Markets Equities"
    LARGE = "US Large Cap"
    DURATION = "Duration"
    LONG = "Long-Dated Bonds"
    text = {"match_basis": "unverified", "outcome": "not_checked", "found": ()}

    # A plain call with no PDF to check against: its page stays an unverified claim.
    plain = build.call(beta, LARGE, "O", "We favour large caps in the outlook.", match_basis="unverified", outcome="no_pdf", found=())
    build.result("Beta Partners", LARGE, "O", [plain])

    # The same view in two documents, merged. Second passage found by reading columns.
    merged_one = build.call(alpha_one, EM, "O", "We prefer emerging markets over the horizon.", confidence=92)
    merged_two = build.call(alpha_two, EM, "O", "Emerging markets remain our preferred region.",
                            locator="", cited=(), outcome="added", match_basis="columns", confidence=80, pages=(7,), found=(7,))
    merge = build.decision("exact_scope", "reconcile_exact_merge",
                           [build.member(merged_one, "winner"), build.member(merged_two, "merged")], verdict="same_claim", rule="same_view_merge")
    merged_result = build.result(ALPHA, EM, "O", [merged_one, merged_two], decisions=(merge,),
                                 reasons=(build.reason("page_added", passage=merged_two.passage_id),))
    build.failure("merged_by_reconcile", document=alpha_two, call=merged_two, related=merged_result, decision=merge)

    if historical:
        # Two views left open on one firm and leaf: both stand, tied by their decision.
        open_over = build.call(alpha_one, LARGE, "O", "Large caps look attractive from here.")
        open_under = build.call(alpha_two, LARGE, "U", "We would underweight large caps here.")
        open_decision = build.decision("exact_scope", "reconcile_exact_unresolved",
                                       [build.member(open_over, "kept_unresolved"), build.member(open_under, "kept_unresolved")],
                                       verdict="same_claim", rule="needs_human")
        for call, view in ((open_over, "O"), (open_under, "U")):
            build.result(ALPHA, LARGE, view, [call], decisions=(open_decision,), unresolved=(open_decision,),
                         reasons=(build.reason("conflict_unresolved", decision=open_decision),))

    # Near-leaf supersede: the other view's wording stays in the kept row.
    duration = build.call(alpha_one, DURATION, "U", "We prefer credit risk to duration risk.")
    long_bonds = build.call(alpha_one, LONG, "O", "Long bonds could do well if rates fall.", confidence=70, basis="inferred")
    supersede = build.decision("near_leaf", "reconcile_near_leaf_supersede",
                               [build.member(duration, "winner"), build.member(long_bonds, "superseded")], verdict="same_claim", canonical=DURATION)
    near_result = build.result(ALPHA, DURATION, "U", [duration, long_bonds], decisions=(supersede,),
                               reasons=(build.reason("near_leaf_superseded", decision=supersede),
                                        build.reason("basis_inferred", passage=long_bonds.passage_id)))
    build.failure("near_leaf_superseded", document=alpha_one, call=long_bonds, related=near_result, decision=supersede)

    # A failed near-leaf cluster flags its rows with no note at all.
    silent_a = build.call(alpha_two, "Duration - Long", "N", "Duration looks fairly valued for now.")
    silent_b = build.call(alpha_two, "Duration - Short", "N", "Long bonds look fairly valued for now.")
    failed_cluster = build.decision("near_leaf", "reconcile_near_leaf_needs_human",
                                    [build.member(silent_a, "kept_unresolved"), build.member(silent_b, "kept_unresolved")], verdict="needs_human")
    for call, leaf in ((silent_a, "Duration - Long"), (silent_b, "Duration - Short")):
        build.result(ALPHA, leaf, "N", [call], decisions=(failed_cluster,), unresolved=(failed_cluster,),
                     reasons=(build.reason("near_leaf_needs_human", decision=failed_cluster),))

    # Precedence: the losing view leaves no passage in the kept row.
    kept = build.call(beta, EM, "O", "We hold more emerging markets than the benchmark.", match_basis="unverified", outcome="no_pdf", found=())
    lost = build.call(beta, EM, "N", "Emerging markets are a neutral position for us.", match_basis="unverified", outcome="no_pdf", found=(), confidence=60)
    precedence = build.decision("exact_scope", "reconcile_exact_precedence", [build.member(kept, "winner"), build.member(lost, "superseded")],
                                verdict="same_claim", rule="confidence")
    kept_result = build.result("Beta Partners", EM, "O", [kept], displaced=(lost,), decisions=(precedence,),
                               reasons=(build.reason("precedence_resolved", decision=precedence),))
    build.failure("superseded_by_reconcile", document=beta, call=lost, related=kept_result, decision=precedence)

    # A locator naming no page, prose so no region is required.
    sp = build.call(alpha_one, "US Growth", "N", "The S&P 500 sits at fair value for us.", locator="S&P 500 table", cited=(),
                    region="S&P 500 table", match_basis="not_found", outcome="not_found", pages=(), found=(), chunk_id="char:8000-16000")
    build.result(ALPHA, "US Growth", "N", [sp])

    # A passage read from a flagged PDF page.
    pdf = build.call(alpha_one, "Duration - Intermediate", "O", "Duration dial sits at overweight", kind="visual", chunk_id="pdf:p4-5", locator="p.4 - 'Dials' chart",
                     cited=(4,), region="'Dials' chart", match_basis="pdf_read", outcome="pdf_read", pages=(4,), found=(), tier="none")
    build.result(ALPHA, "Duration - Intermediate", "O", [pdf])

    # A retained duplicate whose checker was unclear: its reason binds to its passage.
    held = build.call(gamma, EM, "N", "Emerging markets are a neutral holding here.")
    retained = build.call(gamma, EM, "N", "We keep emerging markets at neutral weight.", checker_status="unclear", strength="adequate")
    same_view = build.decision("assembly", "assembly_same_view", [build.member(held, "winner"), build.member(retained, "merged")])
    held_result = build.result(GAMMA, EM, "N", [held, retained], decisions=(same_view,))
    build.failure("duplicate_same_view", document=gamma, chunk_id="char:0-8000", call=retained, related=held_result, decision=same_view)

    # Per-call review facts on a primary passage.
    build.result(GAMMA, DURATION, "UNCERTAIN", [build.call(gamma, DURATION, "UNCERTAIN", "Duration could go either way next year.", confidence=60)])
    build.result(GAMMA, LONG, "O", [build.call(gamma, LONG, "O", "Long bonds might rally from here.", confidence=40, conflict=True, language="none")])
    build.result(GAMMA, LARGE, "O", [build.call(gamma, LARGE, "O", "Large caps look good to us.", checker_status="missing", strength=None)])
    build.failure("checker_error", document=gamma, chunk_id="checker")

    # Stated beats inferred: a same-view inference is retained, a challenge is displaced.
    stated = build.call(gamma, "Frontier Markets Equities", "O", "We are overweight emerging markets now.")
    corroborates = build.call(gamma, "Frontier Markets Equities", "O", "Emerging markets should keep outperforming.", basis="inferred")
    challenge = build.call(gamma, "Frontier Markets Equities", "U", "Emerging markets could lag on rate risk.", basis="inferred", **text)
    implied = build.decision("assembly", "assembly_stated_over_implied",
                             [build.member(stated, "winner"), build.member(corroborates, "merged"), build.member(challenge, "challenger")])
    implied_result = build.result(GAMMA, "Frontier Markets Equities", "O", [stated, corroborates], displaced=(challenge,), decisions=(implied,),
                                  reasons=(build.reason("implied_challenge", decision=implied), build.reason("basis_inferred", passage=corroborates.passage_id)))
    build.failure("duplicate_same_view", document=gamma, chunk_id="char:0-8000", call=corroborates, related=implied_result, decision=implied)
    build.failure("implied_challenges_stated", document=gamma, chunk_id="char:0-8000", call=challenge, related=implied_result, decision=implied)

    # The arbiter's loser was read from the PDF but lost before the page check.
    arbiter_win = build.call(alpha_two, "Duration - Short-to-Intermediate", "O", "We prefer more duration this year.")
    arbiter_lost = build.call(alpha_two, "Duration - Short-to-Intermediate", "U", "Duration dial sits at underweight", kind="visual", chunk_id="pdf:p4-5", locator="p.5 - 'Dials' chart",
                              cited=(5,), region="'Dials' chart", pages=(5,), tier="none", **text)
    arbiter = build.decision("assembly", "assembly_arbiter", [build.member(arbiter_win, "winner"), build.member(arbiter_lost, "arbitrated_out")])
    arbiter_result = build.result(ALPHA, "Duration - Short-to-Intermediate", "O", [arbiter_win], displaced=(arbiter_lost,), decisions=(arbiter,),
                                  reasons=(build.reason("arbiter_resolved", decision=arbiter),))
    build.failure("arbitrated_out", document=alpha_two, chunk_id="pdf:p4-5", call=arbiter_lost, related=arbiter_result, decision=arbiter)

    # The arbiter named no winner: no result, explicit failure rows.
    open_one = build.call(gamma, DURATION, "O", "More duration suits this phase.", **text)
    open_two = build.call(gamma, DURATION, "U", "Less duration suits this phase.", **text)
    dropped_open = build.decision("assembly", "assembly_unresolved", [build.member(open_one, "dropped_unresolved"), build.member(open_two, "dropped_unresolved")])
    for call in (open_one, open_two):
        build.failure("unresolved_conflict", document=gamma, chunk_id="char:0-8000", call=call, decision=dropped_open)

    # One call fanned out across leaves on the same evidence.
    fan_kept = build.call(gamma, "US Small Cap", "N", "Large caps sit at neutral for us.")
    fan_dropped = build.call(gamma, EM, "N", "Large caps sit at neutral for us.", **text)
    cross = build.decision("assembly", "assembly_cross_leaf", [build.member(fan_kept, "kept"), build.member(fan_dropped, "dropped")])
    fan_result = build.result(GAMMA, "US Small Cap", "N", [fan_kept], decisions=(cross,))
    build.failure("duplicate_cross_leaf", document=gamma, chunk_id="char:0-8000", call=fan_dropped, related=fan_result, decision=cross)

    # The shared-evidence gate: ranked, kept together, and failed closed.
    ranked_kept = build.call(alpha_two, "Cash/Money Markets", "O", "Long bonds and duration both look attractive here.")
    ranked_dropped = build.call(alpha_two, EM, "U", "Long bonds and duration both look attractive here.", **text)
    ranked = build.decision("shared_evidence", "assembly_shared_evidence", [build.member(ranked_kept, "kept"), build.member(ranked_dropped, "dropped")])
    ranked_result = build.result(ALPHA, "Cash/Money Markets", "O", [ranked_kept], decisions=(ranked,),
                                 reasons=(build.reason("shared_evidence_most_compelling", decision=ranked),))
    build.failure("shared_evidence_weaker_fit", document=alpha_two, chunk_id="char:0-8000", call=ranked_dropped, related=ranked_result, decision=ranked)

    shared_a = build.call(beta, DURATION, "O", "Both duration and long bonds should gain.", match_basis="unverified", outcome="no_pdf", found=())
    shared_b = build.call(beta, LONG, "O", "Both duration and long bonds should gain.", match_basis="unverified", outcome="no_pdf", found=())
    shared = build.decision("shared_evidence", "assembly_shared_evidence", [build.member(shared_a, "kept"), build.member(shared_b, "kept")])
    for call, leaf in ((shared_a, DURATION), (shared_b, LONG)):
        build.result("Beta Partners", leaf, "O", [call], decisions=(shared,), reasons=(build.reason("shared_evidence_kept_separate", decision=shared),))

    failed_a = build.call(beta, "Duration - Long", "N", "Duration and long bonds look balanced.", match_basis="unverified", outcome="no_pdf", found=())
    failed_b = build.call(beta, "Duration - Short", "N", "Duration and long bonds look balanced.", match_basis="unverified", outcome="no_pdf", found=())
    gate_failed = build.decision("shared_evidence", "assembly_shared_evidence_failed", [build.member(failed_a, "kept_unresolved"), build.member(failed_b, "kept_unresolved")])
    for call, leaf in ((failed_a, "Duration - Long"), (failed_b, "Duration - Short")):
        build.result("Beta Partners", leaf, "N", [call], decisions=(gate_failed,), unresolved=(gate_failed,),
                     reasons=(build.reason("shared_evidence_unranked", decision=gate_failed),))

    # The sibling tripwire: opposite views on identical evidence.
    sibling_o = build.call(beta, "US Mid Cap", "N", "Stocks face a mixed picture this year.", match_basis="unverified", outcome="no_pdf", found=())
    sibling_u = build.call(beta, "US Small Cap", "U", "Stocks face a mixed picture this year.", match_basis="unverified", outcome="no_pdf", found=())
    sibling = build.decision("assembly", "assembly_sibling_tripwire", [build.member(sibling_o, "kept"), build.member(sibling_u, "kept")])
    for call, leaf, view in ((sibling_o, "US Mid Cap", "N"), (sibling_u, "US Small Cap", "U")):
        build.result("Beta Partners", leaf, view, [call], decisions=(sibling,), reasons=(build.reason("sibling_opposite_views", decision=sibling),))

    # Distinct claims with one view are still merged, and say so.
    distinct_a = build.call(alpha_one, LONG, "N", "Long bonds are fine for income buyers.")
    distinct_b = build.call(alpha_two, LONG, "N", "Long bonds are fine for liability matching.")
    distinct = build.decision("exact_scope", "reconcile_exact_merge", [build.member(distinct_a, "winner"), build.member(distinct_b, "merged")],
                              verdict="distinct_claims", rule="same_view_merge")
    distinct_result = build.result(ALPHA, LONG, "N", [distinct_a, distinct_b], decisions=(distinct,),
                                   reasons=(build.reason("distinct_same_view_merged", decision=distinct),))
    build.failure("merged_by_reconcile", document=alpha_two, call=distinct_b, related=distinct_result, decision=distinct)

    # A superseded row that held a retained duplicate. The loser's assembly decision is
    # not in the winner's lineage, and its duplicate's evidence is gone from the row.
    top = build.call(gamma, "Duration - Long", "U", "Long bonds carry too much risk for us.", confidence=85)
    loser = build.call(alpha_one, "Frontier Markets Equities", "U", "We are cutting emerging markets now.", confidence=80)
    loser_dup = build.call(alpha_one, "Frontier Markets Equities", "U", "Emerging markets are a source of funds for us.", confidence=70)
    alpha_winner = build.call(alpha_one, "Frontier Markets Equities", "N", "We now hold emerging markets at benchmark weight.", confidence=85)
    loser_same_view = build.decision("assembly", "assembly_same_view", [build.member(loser, "winner"), build.member(loser_dup, "merged")])
    displacing = build.decision("exact_scope", "reconcile_exact_precedence", [build.member(alpha_winner, "winner"), build.member(loser, "superseded", extra=(loser_dup,))],
                                verdict="distinct_claims", rule="recency")
    displacing_result = build.result(ALPHA, "Frontier Markets Equities", "N", [alpha_winner], displaced=(loser, loser_dup), decisions=(displacing,),
                                     reasons=(build.reason("precedence_resolved", decision=displacing),))
    build.failure("superseded_by_reconcile", document=alpha_one, call=loser, related=displacing_result, decision=displacing)
    build.failure("duplicate_same_view", document=alpha_one, chunk_id="char:0-8000", call=loser_dup, related=displacing_result, decision=loser_same_view)
    build.result(GAMMA, "Duration - Long", "U", [top])

    if historical:
        # The two other open forms of the exact pass.
        # A failed scope gate keeps every row, here two rows holding the same view.
        scope_a = build.call(alpha_one, LONG, "O", "Long bonds suit this phase for now.")
        scope_b = build.call(alpha_two, LONG, "O", "Long bonds suit the next phase as well.")
        scope_failed = build.decision("exact_scope", "reconcile_exact_unresolved", [build.member(scope_a, "kept_unresolved"), build.member(scope_b, "kept_unresolved")],
                                      verdict="needs_human", rule="needs_human")
        for call in (scope_a, scope_b):
            build.result(ALPHA, LONG, "O", [call], decisions=(scope_failed,), unresolved=(scope_failed,), reasons=(build.reason("scope_needs_human", decision=scope_failed),))
        claim_a = build.call(beta, DURATION, "U", "Short duration suits the coming year.", match_basis="unverified", outcome="no_pdf", found=())
        claim_b = build.call(beta, DURATION, "UNCERTAIN", "Long duration may help after the coming year.", match_basis="unverified", outcome="no_pdf", found=(), confidence=60)
        claims = build.decision("exact_scope", "reconcile_exact_unresolved", [build.member(claim_a, "kept_unresolved"), build.member(claim_b, "kept_unresolved")],
                                verdict="distinct_claims", rule="")
        build.result("Beta Partners", DURATION, "U", [claim_a], decisions=(claims,), unresolved=(claims,), reasons=(build.reason("distinct_unresolved", decision=claims),))
        build.result("Beta Partners", DURATION, "UNCERTAIN", [claim_b], decisions=(claims,), unresolved=(claims,), reasons=(build.reason("distinct_unresolved", decision=claims),))

    # Near-leaf merge and a row the judge kept apart.
    nl_win = build.call(beta, "Duration - Short-to-Intermediate", "U", "Long bonds will struggle in this cycle.", match_basis="unverified", outcome="no_pdf", found=())
    nl_merged = build.call(beta, DURATION, "O", "Long-dated exposure is unattractive in this cycle.", match_basis="unverified", outcome="no_pdf", found=(), confidence=70)
    nl_merge_members = [build.member(nl_win, "winner"), build.member(nl_merged, "superseded")]
    near_merge = build.decision("near_leaf", "reconcile_near_leaf_supersede", nl_merge_members, verdict="same_claim", canonical="Duration - Short-to-Intermediate")
    near_merge_result = build.result("Beta Partners", "Duration - Short-to-Intermediate", "U", [nl_win, nl_merged], decisions=(near_merge,), reasons=(build.reason("near_leaf_superseded", decision=near_merge),))
    build.failure("near_leaf_superseded", document=beta, call=nl_merged, related=near_merge_result, decision=near_merge)

    same_win = build.call(gamma, "Duration - Short", "N", "Duration is close to where we want it.")
    same_other = build.call(gamma, LONG, "N", "Long-dated bonds are close to where we want them.", confidence=70)
    near_same = build.decision("near_leaf", "reconcile_near_leaf_merge", [build.member(same_win, "winner"), build.member(same_other, "merged")], verdict="same_claim", canonical="Duration - Short")
    near_same_result = build.result(GAMMA, "Duration - Short", "N", [same_win, same_other], decisions=(near_same,), reasons=(build.reason("near_leaf_merged", decision=near_same),))
    build.failure("near_leaf_merged", document=gamma, call=same_other, related=near_same_result, decision=near_same)

    apart = build.call(alpha_two, "US Value", "N", "Large caps are a neutral call at this point.")
    apart_decision = build.decision("near_leaf", "reconcile_near_leaf_distinct", [build.member(apart, "kept")], verdict="distinct")
    build.result(ALPHA, "US Value", "N", [apart], decisions=(apart_decision,))

    # Information-only reasons.
    thin = build.call(alpha_two, "US Small Cap", "U", "Emerging markets might lag slightly.", strength="thin")
    build.result(ALPHA, "US Small Cap", "U", [thin], reasons=(build.reason("checker_thin"),))
    unset = build.call(beta, "Frontier Markets Equities", "U", "Emerging markets look expensive to us.", match_basis="unverified", outcome="no_pdf", found=())
    build.result("Beta Partners", "Frontier Markets Equities", "U", [unset], reasons=(build.reason("checker_strength_missing"),))
    delta = build.call(gamma, "Duration - Short-to-Intermediate", "U", "We forecast ten-year yields up 30bp from here.", basis="forecast_delta")
    build.result(GAMMA, "Duration - Short-to-Intermediate", "U", [delta], reasons=(build.reason("basis_forecast_delta"),))
    degraded = build.call(gamma, "US Mid Cap", "U", "Emerging markets face higher rates ahead.", degraded=True, tier="subsequence")
    build.result(GAMMA, "US Mid Cap", "U", [degraded], reasons=(build.reason("evidence_degraded"),))
    visual = build.call(gamma, "US Value", "U", "Large caps underweight in the grid", kind="table", locator="p.3 - 'Views' table", region="'Views' table", visual=True, tier="none")
    build.result(GAMMA, "US Value", "U", [visual], reasons=(build.reason("visual_unverified_by_text"),))
    dial_on_prose = build.call(beta, "Cash/Money Markets", "O", "Our dial on duration is overweight.", language="explicit_dial", match_basis="unverified", outcome="no_pdf", found=())
    build.result("Beta Partners", "Cash/Money Markets", "O", [dial_on_prose], reasons=(build.reason("call_language_downgraded"),))

    # Page-check reasons.
    corrected = build.call(alpha_two, "Global ex-US Growth", "U", "Long bonds lose out when curves steepen.", outcome="corrected", pages=(9,), found=(9,))
    build.result(ALPHA, "Global ex-US Growth", "U", [corrected], reasons=(build.reason("page_corrected"),))
    ambiguous = build.call(alpha_one, "US Mid Cap", "UNCERTAIN", "This same boilerplate sits on two pages.", confidence=60, match_basis="ambiguous", outcome="ambiguous", pages=(), found=(3, 4))
    build.result(ALPHA, "US Mid Cap", "UNCERTAIN", [ambiguous], reasons=(build.reason("page_removed_ambiguous"),))
    removed = build.call(alpha_two, "Global ex-US Value", "UNCERTAIN", "This quote is not on any page of the PDF.", confidence=60, match_basis="not_found", outcome="not_found", pages=(), found=())
    build.result(ALPHA, "Global ex-US Value", "UNCERTAIN", [removed], reasons=(build.reason("page_removed_not_found"),))
    unverified = build.call(gamma, "Global ex-US Value", "O", "We favor holding more long bonds here.",
                            match_basis="unverified", outcome="not_found", found=())
    build.result(GAMMA, "Global ex-US Value", "O", [unverified])

    # A PDF-only source, read through native page chunks.
    native = build.document("native", "Native Research", native_pdf=True)
    from_pdf = build.call(native, LARGE, "O", "Large caps remain our preferred holding.", chunk_id="p1-5", match_basis="unverified", outcome="no_pdf", found=())
    build.result("Native Research", LARGE, "O", [from_pdf])

    # An analyst source group under two firm spellings the join key does not fold.
    group_one = build.document("group-one", "Delta Group", group="group-1")
    group_two = build.document("group-two", "Delta Holdings", group="group-1")
    grouped_win = build.call(group_one, DURATION, "O", "Duration is attractive at these yields.")
    grouped_dup = build.call(group_two, DURATION, "O", "We see value in adding duration.", confidence=80)
    grouped = build.decision("assembly", "assembly_same_view", [build.member(grouped_win, "winner"), build.member(grouped_dup, "merged")])
    grouped_result = build.result("Delta Group", DURATION, "O", [grouped_win, grouped_dup], decisions=(grouped,))
    build.failure("duplicate_same_view", document=group_two, chunk_id="char:0-8000", call=grouped_dup, related=grouped_result, decision=grouped)

    # Explicit failures with no validated call.
    hard = {
        "taxonomy_no_match": {"leaf": "Invented Leaf", "taxonomy_match": "none"},
        "quote_not_found": {},
        "quote_not_found_visual": {"verifier_record": rc.ModelRecordRef("verifier-attempt", 1)},
        "visual_locator_missing": {"kind": "table", "locator": "S&P 500 table", "cited": (), "region": "S&P 500 table", "specific": False},
        "evidence_check_failed": {"kind": "table", "locator": "p.3 - 'Rankings' table", "region": "'Rankings' table"},
        "delta_below_materiality": {"basis": "forecast_delta"},
        "checker_sign_mismatch": {},
        "checker_not_forward_looking": {},
        "checker_asset_mismatch": {},
    }
    for code, fields in hard.items():
        options = dict(fields)
        leaf = options.pop("leaf", EM)
        candidate = build.candidate(gamma, leaf, "N", f"Invented quote that fails with {code}.", **options)
        build.failure(code, document=gamma, chunk_id="char:0-8000", candidate=candidate)

    # A scored call with no kept row or source record to show it on.
    orphan = build.call(gamma, LARGE, "UNCERTAIN", "Metadata for this source went missing.", confidence=60, **text)
    build.failure("source_metadata_missing", document=gamma, chunk_id="char:0-8000", call=orphan)

    # Failures with no candidate.
    build.failure("json_parse_error", document=alpha_two, chunk_id="char:8000-16000")
    build.failure("engine_error", document=alpha_two, chunk_id="char:16000-24000")
    build.failure("ingest_error", document=None, chunk_id="ingest", source_ref="unreadable-source")
    return build.finish()


def refreshed(results: rc.ResultsFile) -> rc.ResultsFile:
    """Recompute the hashes that cover a mutated record, so a test sees the rule it
    means to break and not only a stale hash."""
    passages = {item.passage_id: item for item in results.passages}
    calls = {item.call_id: item for item in results.validated_calls}
    candidates = {item.candidate_id: item for item in results.candidates}
    records = tuple(replace(item, result_version=rc.result_version(item, passages, calls, candidates)) for item in results.results)
    file = replace(results, results=records)
    return replace(file, content_sha256=rc.content_sha256(file))
