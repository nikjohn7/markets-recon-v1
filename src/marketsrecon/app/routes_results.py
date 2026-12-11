"""Results, the evidence panel, failures, and page and document serving."""
from __future__ import annotations

import re

from fastapi import APIRouter, Request
from fastapi.responses import Response

from marketsrecon.app import pages, results_view, service
from marketsrecon.app.errors import AppError, not_found
from marketsrecon.app.storage import valid_batch_id
from marketsrecon.app.web import data, redirect, render

router = APIRouter()

RESULT_ID = re.compile(r"res_[0-9a-f]{32}")
PASSAGE_ID = re.compile(r"pas_[0-9a-f]{32}")


def _context(request: Request, bid: str):
    """Registry record, status, view, frozen plan (or None) and results index (or None, or an error)."""
    record, status, view = service.view_batch(data(request), valid_batch_id(bid))
    plan = status.plan if status is not None else None
    index, error = None, None
    if view.outputs_ready and "reconcile" in view.outputs:
        try:
            index = results_view.load_index(data(request).job_dir(bid))
        except AppError as exc:
            error = exc
    return record, status, view, plan, index, error


def _exports_ready(status, view) -> bool:
    return bool(status is not None and "export" in view.outputs and "export" in status.completed_outputs)


def _results_page(request: Request, bid: str, selected: str | None, *, fragment: bool = False):
    record, status, view, plan, index, error = _context(request, bid)
    query = results_view.Query.parse(request.query_params)
    links = results_view.source_links(plan) if plan is not None else {}
    page = results_view.query_results(bid, index, links, query) if index is not None else None
    panel = None
    if selected is not None:
        if RESULT_ID.fullmatch(selected) is None:
            raise not_found("No result has this ID.")
        if index is not None:
            panel = results_view.evidence(bid, index, links, selected)
            if panel is None:
                raise not_found("No result has this ID.")
    context = {
        "bid": bid, "view": view, "active_tab": "results", "query": query, "page": page, "panel": panel,
        "error": error, "ready": index is not None, "exports_ready": _exports_ready(status, view),
        "header_line": results_view.header_line(index, view.documents, view.failed_documents)
        if index is not None and view.line is None else None,
        "page_numbers": results_view.page_numbers(page.page, page.pages) if page else [],
        "read_only_note": results_view.READ_ONLY_NOTE, "unresolved_text": results_view.UNRESOLVED_TEXT,
        "view_word": results_view.view_word, "review_labels": results_view.REVIEW_LABELS,
        "basis_labels": results_view.BASIS_LABELS, "origin_labels": results_view.ROW_ORIGIN_LABELS,
        "views": results_view.VIEWS, "bands": results_view.BANDS,
    }
    if fragment:
        if panel is None:
            raise not_found("No result has this ID.")
        return render(request, "results_panel.html", context)
    return render(request, "results.html", context)


@router.get("/batches/{bid}/results")
def results(request: Request, bid: str):
    selected = request.query_params.get("result") or None
    return _results_page(request, bid, selected)


@router.get("/batches/{bid}/results/{result_id}")
def result_detail(request: Request, bid: str, result_id: str):
    return _results_page(request, bid, result_id, fragment=request.query_params.get("fragment") == "1")


@router.get("/batches/{bid}/failures")
def failures(request: Request, bid: str):
    record, status, view, plan, index, error = _context(request, bid)
    model = results_view.failures_view(plan, status, index) if plan is not None else None
    return render(request, "failures.html", {
        "bid": bid, "view": view, "active_tab": "failures", "model": model, "error": error,
        "exports_ready": _exports_ready(status, view),
        "calls_line": results_view.calls_line(view.calls_used, view.call_limit) if plan is not None else None,
        "header_line": results_view.header_line(index, view.documents, view.failed_documents)
        if index is not None and view.line is None else None,
    })


@router.get("/batches/{bid}/sources/{source_id}/pages/{page}.png")
def source_page(request: Request, bid: str, source_id: str, page: str):
    image = pages.page_png(data(request), valid_batch_id(bid), source_id, page)
    return Response(content=image, media_type="image/png", headers={
        "X-Content-Type-Options": "nosniff", "Content-Disposition": "inline",
    })


@router.get("/batches/{bid}/sources/{source_id}/document")
def source_document(request: Request, bid: str, source_id: str):
    store = data(request)
    if pages.frozen_source(store, valid_batch_id(bid), source_id).pdf_only:
        return redirect(f"/batches/{bid}/sources/{source_id}/pages/1.png")
    source, text = pages.document_text(store, bid, source_id)
    record, status, view = service.view_batch(store, bid)
    before, mark, after = text, "", ""
    passage_id = request.query_params.get("passage") or ""
    if PASSAGE_ID.fullmatch(passage_id) and view.outputs_ready and "reconcile" in view.outputs:
        try:
            index = results_view.load_index(store.job_dir(bid))
        except AppError:
            index = None
        passage = index.passages.get(passage_id) if index is not None else None
        document = index.documents.get(passage.document_version_id) if passage is not None else None
        if passage is not None and document is not None and document.source_id == source.source_id:
            for span in passage.spans:
                start = text.find(span) if span else -1
                if start >= 0:
                    before, mark, after = text[:start], span, text[start + len(span):]
                    break
    return render(request, "document.html", {
        "bid": bid, "view": view, "source": source, "before": before, "mark": mark, "after": after,
    })
