"""Render legacy deliverable rows from the authoritative results contract."""
from __future__ import annotations

from marketsrecon import assemble, confidence, export, results as rc
from marketsrecon.commentary import Commentary, Segment, row_columns


def output_rows(data: rc.ResultsFile) -> list[dict[str, str]]:
    passages = {p.passage_id: p for p in data.passages}
    rows = []
    for result in rc.results_by_call(data):
        d = result.display
        commentary = row_columns(Commentary(tuple(
            Segment(passages[pid].source_title, passages[pid].locator.display,
                    passages[pid].reasoning, " ... ".join(passages[pid].spans),
                    passages[pid].locator.cited_pages, passages[pid].evidence_origin,
                    passages[pid].document_version_id)
            for pid in result.passage_ids), d.reviewer_notes))
        rows.append({
            "Firm": result.firm, "Date": d.date, "Source": d.source, "URL": d.url,
            "Sub-Asset Class": result.sub_asset_class, "Asset Class Category": result.asset_class_category,
            "Canva Groupings": result.canva_groupings, "Asset Class": result.asset_class,
            "View": result.view, **commentary, "confidence": str(result.confidence), "band": result.band,
            "review_flag": result.review_status, "basis": result.basis, "checker_strength": result.checker_strength or "",
            "call_language": result.call_language, "quote_match": "" if result.quote_match == "none" else result.quote_match,
            "evidence_origin": result.evidence_origin,
        })
    return rows


def source_failure_rows(data: rc.ResultsFile) -> list[dict[str, str]]:
    candidates = {c.candidate_id: c for c in data.candidates}
    calls = {c.call_id: c for c in data.validated_calls}
    rows = []
    for f in data.failures:
        if f.reason_code in rc._RECONCILE_FAILURES:
            continue
        c = candidates.get(f.candidate_id)
        call = calls.get(f.call_id)
        if c is None:
            diagnostics = {name: "" for name in assemble.FAILURE_COLUMNS[4:]}
            if f.reason_code in {"qualifier_quote_not_found", "qualifier_unattached"}:
                diagnostics.update(sub_asset_class=f.sub_asset_class, view=f.view or "",
                    evidence_quote=(f.rejected_qualifier.quote if f.rejected_qualifier is not None else
                                    " ... ".join(q.quote for q in f.qualifiers)))
            rows.append({"reason_code": f.reason_code, "message": f.message, "source_id": f.source_ref,
                         "chunk_id": f.chunk_id, **diagnostics})
            continue
        rows.append({"reason_code": f.reason_code, "message": f.message, "source_id": f.source_ref,
                     "chunk_id": f.chunk_id, "sub_asset_raw": c.sub_asset_raw, "sub_asset_class": c.sub_asset_class,
                     "view": c.view, "taxonomy_match": c.taxonomy_match, "evidence_kind": c.evidence_kind,
                     "evidence_quote": " ... ".join(c.evidence_spans), "locator": c.locator_text,
                     "reasoning": c.reasoning, "basis": c.basis, "checker_strength": f.checker_strength or "",
                     "call_language": call.effective_call_language if call else confidence.effective_call_language(c)[0]})
    return rows


def failure_client_rows(data: rc.ResultsFile) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    candidates = {c.candidate_id: c for c in data.candidates}
    def client(f: rc.Failure) -> dict[str, str]:
        what, why = assemble.client_failure_label(f.reason_code)
        c = candidates.get(f.candidate_id)
        notes = f.message or (c.reasoning if c else "") or (" ... ".join(c.evidence_spans) if c else "")
        return {"Firm": f.firm, "Source": f.source_display, "Sub-Asset Class": f.sub_asset_class,
                "View (proposed)": f.view or "", "What happened": what, "Explanation": why, "Evidence / notes": notes}
    source = sorted((f for f in data.failures if f.reason_code not in rc._RECONCILE_FAILURES
                     and f.reason_code not in assemble._CLIENT_FILE_EXCLUDED_CODES),
                    key=lambda f: assemble.client_failure_rank(f.reason_code))
    reconcile = [client(f) for f in data.failures if f.reason_code in rc._RECONCILE_FAILURES]
    return export.merge_failure_rows([client(f) for f in source], reconcile), reconcile


def pagecheck_rows(data: rc.ResultsFile) -> list[dict[str, str]]:
    calls = {c.call_id: c for c in data.validated_calls}
    candidates = {c.candidate_id: c for c in data.candidates}
    documents = {d.document_version_id: d for d in data.documents}
    rows = []
    for p in data.passages:
        if p.page_outcome == "not_checked":
            continue
        c = candidates[calls[p.call_id].candidate_id]
        rows.append({"Firm": documents[p.document_version_id].firm, "Source": p.source_title,
                     "Sub-Asset Class": c.sub_asset_class, "View": c.view, "outcome": p.page_outcome,
                     "cited_pages": ", ".join(f"p.{n}" for n in p.locator.cited_pages),
                     "found_pages": ", ".join(f"p.{n}" for n in p.locator.found_pages),
                     "locator_before": p.locator.display_before_check, "locator_after": p.locator.display,
                     "evidence": " ... ".join(p.spans)})
    return rows


def exact_audit_rows(data: rc.ResultsFile) -> list[dict[str, str]]:
    from marketsrecon.reconcile import _pipe_join_dedupe
    rows = []
    merge_winners = set()
    for d in data.decisions:
        if not d.kind.startswith("reconcile_exact"):
            continue
        winner = next((m for m in d.members if m.role == "winner"), None)
        if d.kind == "reconcile_exact_merge" and winner is not None:
            merge_winners.add(winner.primary_call_id)
        if winner is None:
            surviving = "(all rows kept)"
        elif d.kind == "reconcile_exact_merge" or d.kind in rc.VIEW_DECISION_KINDS:
            surviving = _pipe_join_dedupe([m.source_display for m in d.members if m.role in ("winner", "merged")])
        else:
            surviving = winner.source_display
        for m in d.members:
            if d.kind == "reconcile_exact_distinct" and m.primary_call_id in merge_winners:
                continue
            action = m.role
            if d.kind == "reconcile_exact_distinct":
                action = "kept_distinct"
            elif action == "kept_unresolved":
                action = "kept_distinct" if d.verdict == "distinct_claims" else "needs_human"
            rows.append({"Firm": m.firm_display, "Sub-Asset Class": m.sub_asset_class, "action": action,
                         "scope_verdict": d.verdict, "scope_reason": d.reason, "precedence_rule": d.rule,
                         "row_view": m.view, "row_source": m.source_display, "row_date": m.date_display,
                         "row_confidence": str(m.confidence), "row_band": m.band, "row_basis": m.basis,
                         "surviving_row": surviving})
    return rows


def near_leaf_audit_rows(data: rc.ResultsFile) -> list[dict[str, str]]:
    rows = []
    for d in data.decisions:
        if not d.kind.startswith("reconcile_near_leaf"):
            continue
        for m in d.members:
            rows.append({"Firm": m.firm_display, "original_leaf": m.sub_asset_class,
                         "canonical_leaf": d.canonical_leaf or "", "row_view": m.view,
                         "row_source": m.source_display, "row_date": m.date_display, "join_type": "near_leaf",
                         "candidate_generation_rule": " + ".join(d.lanes), "token_overlap": d.token_overlap,
                         "relationship_verdict": d.verdict,
                         "mapping_action": "needs_human" if m.role == "kept_unresolved" else m.role,
                         "review_required": "false" if m.role == "kept" else "true", "mapping_reason": d.reason})
    return rows


def coverage_rows(data: rc.ResultsFile, taxonomy) -> list[dict[str, str]]:
    """Rebuild the pre-near-leaf population from decisions and untouched results."""
    from marketsrecon import reconcile
    near = [d for d in data.decisions if d.kind.startswith("reconcile_near_leaf")]
    before = [reconcile.row_from_raw({"Firm": m.firm_display, "Sub-Asset Class": m.sub_asset_class,
                                      "View": m.view}, "contract", i)
              for d in near for i, m in enumerate(d.members)]
    near_ids = {d.decision_id for d in near}
    for result in data.results:
        if not near_ids.intersection(result.lineage.decision_ids):
            before.append(reconcile.row_from_raw({"Firm": result.firm, "Sub-Asset Class": result.sub_asset_class,
                                                  "View": result.view}, "contract", len(before)))
    merged = [frozenset(m.sub_asset_class for m in d.members) for d in near
              if d.kind in ("reconcile_near_leaf_merge", "reconcile_near_leaf_supersede")]
    return reconcile.coverage_advisory(before, taxonomy, merged)
