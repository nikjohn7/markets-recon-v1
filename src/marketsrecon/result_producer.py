"""Capture reconciliation decisions and build authoritative result records.

The tracker uses the row objects and decisions made by reconciliation itself;
display cells are never parsed to reconstruct decisions or evidence.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone

from marketsrecon import results as rc
from marketsrecon.source_records import SourceRecords, SourceRow


@dataclass
class Tracked:
    primary: str
    contributing: list[str]
    displaced: list[str]
    decisions: list[str]
    reasons: list[rc.ReviewReason]
    qualifiers: list[rc.ValidatedQualifier] = field(default_factory=list)
    distinct_decisions: set[str] = field(default_factory=set)

    @classmethod
    def source(cls, row: SourceRow) -> Tracked:
        return cls(row.primary_call_id, list(row.contributing_call_ids), list(row.displaced_call_ids),
                   list(row.decision_ids), list(row.review_reasons), list(row.qualifiers))


def _unique(items):
    return list(dict.fromkeys(items))


def _reason(code: str, decision: str) -> rc.ReviewReason:
    spec = rc.REVIEW_REASONS[code]
    return rc.ReviewReason(code, spec.severity, spec.stage, "result", None, decision, "")


class Tracker:
    def __init__(self, sources: list[SourceRecords], processing: tuple[rc.ProcessingRef, ...], *,
                 qualifier_experiment: bool = False):
        self.sources = sources
        self.processing = processing
        self.qualifier_experiment = qualifier_experiment
        self.calls = {c.call_id: c for s in sources for c in s.validated_calls}
        self.candidates = {c.candidate_id: c for s in sources for c in s.candidates}
        self.passages = {p.passage_id: p for s in sources for p in s.passages}
        self.documents = {d.document_version_id: d for s in sources for d in s.documents}
        self.decisions = [d for s in sources for d in s.decisions]
        self.failures = []

    def document_ids(self, call_ids) -> tuple[str, ...]:
        """Expand each contributing document to its full analyst source group.

        A source row's display covers every group member even when some supplied
        no passage. Exact merges concatenate those source rows, so their groups
        must remain represented during the subsequent near-leaf pass too.
        """
        identifiers = []
        for cid in call_ids:
            document = self.documents[self.candidates[self.calls[cid].candidate_id].document_version_id]
            if document.group_id is None:
                identifiers.append(document.document_version_id)
            else:
                identifiers.extend(item.document_version_id for item in self.documents.values()
                                   if item.group_id == document.group_id)
        return tuple(_unique(identifiers))

    def member(self, row, track: Tracked, role: str, firm: str | None = None) -> rc.DecisionMember:
        call = self.calls[track.primary]
        candidate = self.candidates[call.candidate_id]
        return rc.DecisionMember(role, track.primary, tuple(track.contributing), candidate.sub_asset_class,
                                 candidate.view, call.confidence, call.band, candidate.basis,
                                 firm or row.firm, row.source_title, row.date)

    def decide(self, stage, kind, members, *, verdict="", rule="", detail="", reason="", canonical=None,
               lanes=(), overlap=""):
        identifier = rc.decision_id(stage, kind, [(m.role, m.call_ids) for m in members], verdict=verdict,
                                    rule=rule, canonical_leaf=canonical)
        decision = rc.Decision(identifier, stage, kind, tuple(members), verdict, rule, detail, reason, canonical,
                               tuple(lanes), overlap, next(p.processing_id for p in self.processing if p.stage == stage), None)
        self.decisions.append(decision)
        return decision

    def exact(self, decision, tracks: dict[int, Tracked]) -> None:
        from marketsrecon import reconcile as rec
        kind = {"merged": "reconcile_exact_merge", "superseded": "reconcile_exact_precedence",
                "distinct": "reconcile_exact_unresolved", "needs_human": "reconcile_exact_unresolved",
                "rule_resolved": "reconcile_exact_rule_resolved",
                "rule_uncertain": "reconcile_exact_rule_uncertain",
                "scope_distinct": "reconcile_exact_distinct"}[decision.action_bucket]
        role = {rec.ACTION_WINNER: "winner", rec.ACTION_MERGED: "merged", rec.ACTION_SUPERSEDED: "superseded",
                rec.ACTION_KEPT_DISTINCT: "kept_unresolved", rec.ACTION_NEEDS_HUMAN: "kept_unresolved"}
        if kind == "reconcile_exact_distinct":
            role[rec.ACTION_KEPT_DISTINCT] = "kept"
        members = [self.member(row, tracks[id(row)], role[decision.per_row_action[id(row)]]) for row in decision.members]
        record = self.decide("exact_scope", kind, members, verdict=decision.scope.verdict,
                             rule=decision.precedence_rule, detail=decision.rule_detail, reason=decision.scope.reason)
        record = replace(record, model_record=decision.scope.model_record)
        self.decisions[-1] = record
        if kind == "reconcile_exact_distinct":
            for row in decision.members:
                track = tracks[id(row)]
                track.decisions.append(record.decision_id)
                track.distinct_decisions.add(record.decision_id)
            return
        if kind == "reconcile_exact_unresolved":
            code = {"needs_human": "scope_needs_human", "same_claim": "conflict_unresolved",
                    "distinct_claims": "distinct_unresolved"}[decision.scope.verdict]
            for row in decision.members:
                track = tracks[id(row)]
                track.decisions.append(record.decision_id)
                track.reasons.append(_reason(code, record.decision_id))
            return
        winner = next(row for row in decision.members if decision.per_row_action[id(row)] == rec.ACTION_WINNER)
        track = tracks[id(winner)]
        track.decisions.append(record.decision_id)
        if kind == "reconcile_exact_precedence":
            track.reasons.append(_reason("precedence_resolved", record.decision_id))
        elif kind in rc.RULE_DECISION_KINDS:
            code = "conflict_rule_resolved" if kind == "reconcile_exact_rule_resolved" else "conflict_rule_uncertain"
            track.reasons.append(_reason(code, record.decision_id))
        elif decision.scope.verdict == "distinct_claims":
            track.reasons.append(_reason("distinct_same_view_merged", record.decision_id))
        failures = iter(decision.failures)
        for row in decision.members:
            if row is winner:
                continue
            other = tracks[id(row)]
            failure = next(failures)
            # An exact-pass supersede (precedence or recency) drops the row's passages.
            displaced = decision.per_row_action[id(row)] == rec.ACTION_SUPERSEDED
            self.failures.append((failure, other.primary, record.decision_id, tuple(other.qualifiers) if displaced else ()))
            if displaced:
                track.displaced.extend(other.contributing + other.displaced)
            else:
                self._retain(track, other)

    def _retain(self, winner: Tracked, other: Tracked) -> None:
        # Result-level facts on a retained member become passage-scoped facts.
        pid = self.calls[other.primary].passage_id
        winner.reasons.extend(replace(reason, scope="passage", passage_id=pid)
                              if (reason.code in rc.FACT_REASON_CODES or reason.code == "checker_strength_missing")
                              and reason.scope == "result" else reason
                              for reason in other.reasons)
        winner.contributing.extend(other.contributing)
        winner.displaced.extend(other.displaced)
        winner.decisions.extend(other.decisions)
        winner.distinct_decisions.update(other.distinct_decisions)
        winner.qualifiers.extend(other.qualifiers)

    def near(self, cluster_decision, verdict, tracks: dict[int, Tracked]) -> None:
        from marketsrecon import reconcile as rec
        cluster = cluster_decision.cluster
        rule, overlap = rec._cluster_rule(cluster)
        lanes = tuple(rule.split(" + ")) if rule else ()
        if cluster_decision.action_bucket == "needs_human":
            members = [self.member(row, tracks[id(row)], "kept_unresolved", cluster.firm) for row in cluster.rows]
            record = self.decide("near_leaf", "reconcile_near_leaf_needs_human", members, verdict="needs_human",
                                 reason=cluster_decision.audits[0].mapping_reason, lanes=lanes, overlap=overlap)
            record = replace(record, model_record=verdict.model_record)
            self.decisions[-1] = record
            for row in cluster.rows:
                tracks[id(row)].decisions.append(record.decision_id)
                tracks[id(row)].reasons.append(_reason("near_leaf_needs_human", record.decision_id))
            return
        failures = iter(cluster_decision.failures)
        for group in cluster_decision.applied_groups:
            members = [cluster.rows[i] for i in group.member_row_ids]
            if len(members) == 1:
                row = members[0]
                record = self.decide("near_leaf", "reconcile_near_leaf_distinct",
                                     [self.member(row, tracks[id(row)], "kept", cluster.firm)],
                                     verdict=group.relationship, reason=group.reason, lanes=lanes, overlap=overlap)
                record = replace(record, model_record=verdict.model_record)
                self.decisions[-1] = record
                tracks[id(row)].decisions.append(record.decision_id)
                continue
            winner = next(row for row in members if cluster_decision.emit[id(row)] is not None)
            same = len({row.view for row in members}) == 1
            kind = "reconcile_near_leaf_merge" if same else "reconcile_near_leaf_supersede"
            ordered = [winner, *(row for row in members if row is not winner)]
            record = self.decide("near_leaf", kind, [self.member(row, tracks[id(row)],
                "winner" if row is winner else "merged" if same else "superseded", cluster.firm) for row in ordered],
                verdict=group.relationship, reason=group.reason, canonical=group.canonical_leaf, lanes=lanes, overlap=overlap)
            record = replace(record, model_record=verdict.model_record)
            self.decisions[-1] = record
            track = tracks[id(winner)]
            track.decisions.append(record.decision_id)
            track.reasons.append(_reason("near_leaf_merged" if same else "near_leaf_superseded", record.decision_id))
            for row in ordered[1:]:
                other = tracks[id(row)]
                failure = next(failures)
                self.failures.append((failure, other.primary, record.decision_id, ()))
                self._retain(track, other)

    def finish(self, rows, tracks, label: str, *, generated_at: str | None = None) -> rc.ResultsFile:
        data = self._build_snapshot(rows, tracks, label, generated_at=generated_at)
        rc.validate_results(data)
        return data

    def _build_snapshot(self, rows, tracks, label: str, *, generated_at: str | None = None) -> rc.ResultsFile:
        decision_map = {d.decision_id: d for d in self.decisions}
        processing = tuple({p.processing_id: p for s in self.sources for p in s.processing}.values()) + self.processing
        superseded_qualifiers = {}
        if self.qualifier_experiment:
            superseded_qualifiers = {cid: qualifiers for f, cid, _, qualifiers in self.failures
                                     if f.reason_code == "superseded_by_reconcile" and qualifiers}
        carried = set()
        all_results = []
        for ordinal, (row, track) in enumerate(zip(rows, tracks, strict=True)):
            primary = self.calls[track.primary]
            candidate = self.candidates[primary.candidate_id]
            passages = tuple(self.calls[cid].passage_id for cid in track.contributing)
            decisions = tuple(_unique(track.decisions))
            reasons = tuple(_unique(track.reasons))
            qualifiers = list(track.qualifiers)
            if superseded_qualifiers:
                # Wait for the final view because the near-leaf pass can change it.
                for did in decisions:
                    for member in rc.same_view_superseded_members(decision_map[did], row.view, track.contributing):
                        for qualifier in superseded_qualifiers.get(member.primary_call_id, ()):
                            if qualifier.view == row.view:
                                qualifiers.append(qualifier)
                                carried.add((member.primary_call_id, qualifier))
            unresolved = tuple(did for did in decisions if decision_map[did].kind in rc.UNRESOLVED_DECISION_KINDS
                               and any(set(track.contributing) & set(member.call_ids)
                                       for member in decision_map[did].members))
            result = rc.AuthoritativeResult(
                result_id=rc.result_id(row.firm_key, row.leaf, row.view, track.contributing),
                result_version="ver_" + "0" * 32, output_ordinal=ordinal,
                firm=row.firm, firm_key=row.firm_key, sub_asset_class=row.leaf,
                asset_class_category=row.raw.get("Asset Class Category", ""),
                canva_groupings=row.raw.get("Canva Groupings", ""), asset_class=row.raw.get("Asset Class", ""),
                view=row.view, confidence=primary.confidence, band=primary.band, basis=candidate.basis,
                checker_strength=self.passages[primary.passage_id].checker.evidence_strength,
                call_language=primary.effective_call_language, quote_match=self.passages[primary.passage_id].quote_match,
                review_status=rc.derive_review_status(reasons), review_reasons=reasons,
                resolution=rc.Resolution("unresolved" if unresolved else "resolved", unresolved), passage_ids=passages,
                evidence_origin=rc.derive_row_origin(self.passages[pid].evidence_origin for pid in passages),
                lineage=rc.Lineage(track.primary, tuple(track.contributing), tuple(_unique(track.displaced)), decisions,
                                   tuple(p.processing_id for p in processing)), decision_ref=None,
                display=rc.ResultDisplay(*(row.raw.get(key, "") for key in ("Date", "Source", "URL", "Reasoning",
                    "Verbatim Evidence", "Locator", "Reviewer Notes", "Full Commentary"))),
                scope=candidate.scope, horizon=candidate.horizon, qualifiers=tuple(_unique(qualifiers)),
            )
            result = replace(result, result_version=rc.result_version(result, self.passages, self.calls, self.candidates))
            all_results.append(result)
        related = {cid: result for result in all_results for cid in
                   (*result.lineage.contributing_call_ids, *result.lineage.displaced_call_ids)}
        retained = {cid for result in all_results for cid in result.lineage.contributing_call_ids}
        failures = [replace(f, related_result_id=related[f.call_id].result_id if f.call_id in related else None,
                            evidence_retained=f.call_id in retained if f.call_id else False)
                    for source in self.sources for f in source.failures]
        for f, cid, decision, qualifiers in self.failures:
            call = self.calls[cid]
            candidate = self.candidates[call.candidate_id]
            document = self.documents[candidate.document_version_id]
            stage = rc.FAILURE_STAGES[f.reason_code]
            failures.append(rc.Failure(
                failure_id=rc.failure_id(f.reason_code, stage, document.source_id, "", candidate=candidate.candidate_id,
                                         decision=decision, occurrence=0),
                reason_code=f.reason_code, stage=stage, scope="candidate", occurrence=0,
                source_ref=document.source_id, firm=f.firm, source_display=f.source, sub_asset_class=f.leaf,
                view=f.view, document_version_id=document.document_version_id, chunk_id="", candidate_id=candidate.candidate_id,
                call_id=cid, related_result_id=related[cid].result_id if cid in related else None,
                evidence_retained=cid in retained, decision_id=decision, message=f.notes, checker_strength=None,
                qualifiers=tuple(q for q in qualifiers if (cid, q) not in carried),
            ))
        documents = tuple(d for s in self.sources for d in s.documents)
        data = rc.ResultsFile("1.0", "content-sha256-v1", "0" * 64,
                              rc.Batch(rc.batch_id(label, (d.document_version_id for d in documents)), label,
                                       generated_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")),
                              processing, documents, tuple(c for s in self.sources for c in s.candidates),
                              tuple(c for s in self.sources for c in s.validated_calls),
                              tuple(p for s in self.sources for p in s.passages), tuple(self.decisions),
                              tuple(all_results), tuple(failures),
                              tuple(_unique(q for source in self.sources for q in source.validated_qualifiers)))
        return replace(data, content_sha256=rc.content_sha256(data))


def processing_ref(captured: dict, engine: str, model: str | None, effort: str | None, near_leaf: bool,
                   *, exact_prompt: str | None) -> tuple[rc.ProcessingRef, ...]:
    """Processing references for the exact and near-leaf passes. The current exact
    pass applies the client's conflict rule in code, so it names no prompt or
    model; only the historical scope gate (`exact_prompt`) does."""
    files = captured["files"]
    clean = None if captured["dirty"] is None else not bool(captured["dirty"])
    refs = []
    stages = [("exact_scope", "reconcile_scope", f"prompts/{exact_prompt}" if exact_prompt else None)]
    if near_leaf:
        stages.append(("near_leaf", "reconcile_nearleaf", "prompts/reconcile_nearleaf.md"))
    for stage, model_stage, prompt in stages:
        prompts = {prompt: files[prompt]} if prompt else {}
        models = (rc.ModelSetting(model_stage, engine, model, effort),) if prompt else ()
        args = (stage, captured["commit"], clean, captured["implementation"],
                files["taxonomy/Asset Class List - Locked.csv"], prompts, models)
        refs.append(rc.ProcessingRef(rc.processing_id(*args), *args))
    return tuple(refs)
