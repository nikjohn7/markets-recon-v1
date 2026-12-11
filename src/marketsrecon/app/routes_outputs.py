"""Outputs, downloads and summaries: exports, summary plans, approval and runs.

Downloads name one entry of a fixed allowlist; the file comes from the
service's verified outputs (see `outputs.py`), never from a request path.
"""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from marketsrecon.app import model_choice, outputs, service
from marketsrecon.app.errors import AppError
from marketsrecon.app.storage import valid_batch_id, valid_summary_id
from marketsrecon.app.web import data, redirect, render

router = APIRouter()

DOWNLOAD_HEADERS = {"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"}


def _batch_context(request: Request, bid: str) -> dict:
    store = data(request)
    record, status, view = service.view_batch(store, valid_batch_id(bid))
    info = outputs.results_info(store, bid, status)
    return {
        "bid": bid, "record": record, "status": status, "view": view, "info": info,
        "state_line": outputs.header_line(view, info), "active_tab": "outputs",
        "batch_busy": outputs.batch_busy(store, bid),
    }


def _attachment(filename: str) -> dict:
    return {**DOWNLOAD_HEADERS, "Content-Disposition": f'attachment; filename="{filename}"'}


# --------------------------------------------------------------------------- #
# Outputs and batch downloads
# --------------------------------------------------------------------------- #


@router.get("/batches/{bid}/outputs")
def outputs_page(request: Request, bid: str):
    context = _batch_context(request, bid)
    store = data(request)
    context["exports"] = outputs.exports(store, bid, context["status"], context["info"])
    context["runs"] = outputs.summary_runs(store, bid, context["record"])
    return render(request, "outputs.html", context)


@router.get("/batches/{bid}/downloads/{name}")
def batch_download(request: Request, bid: str, name: str):
    path, filename, media_type = outputs.batch_download(data(request), valid_batch_id(bid), name)
    return FileResponse(path, media_type=media_type, filename=filename, headers=DOWNLOAD_HEADERS)


# --------------------------------------------------------------------------- #
# Summary plan form
# --------------------------------------------------------------------------- #


def _plan_form(request: Request, bid: str, form: outputs.PlanForm, error: AppError | None = None,
               status_code: int = 200):
    context = _batch_context(request, bid)
    context.update(
        form=form, error=error, rule=outputs.SUMMARY_ID_RULE, format_markdown=outputs.FORMAT_MARKDOWN,
        models=form.models, differs_line=model_choice.DIFFERS,
        preview=outputs.plan_preview(data(request), bid, context["status"]),
        existing=sorted(context["record"].get("summaries", {})),
    )
    return render(request, "summary_new.html", context, status_code=status_code)


@router.get("/batches/{bid}/summaries")
def summary_new(request: Request, bid: str):
    return _plan_form(request, valid_batch_id(bid), outputs.PlanForm())


@router.post("/batches/{bid}/summaries")
async def summary_create(request: Request, bid: str):
    valid_batch_id(bid)
    raw = await request.form()
    form = outputs.PlanForm.from_form(raw)
    try:
        form.read_models(raw)
        if form.update:
            return _plan_form(request, bid, form)
        sid, stages, title = form.validated()
        custom = form.profile == model_choice.CUSTOM
        service.plan_summary(data(request), bid, sid, stages=stages, title=title, claude_access=form.claude_access,
                             gpt_access=form.gpt_access, steps=form.steps if custom else None)
    except AppError as exc:
        return _plan_form(request, bid, form, exc, exc.status_code)
    return redirect(f"/batches/{bid}/summaries/{sid}")


# --------------------------------------------------------------------------- #
# Summary page in every state
# --------------------------------------------------------------------------- #


def _summary_page(request: Request, bid: str, sid: str, *, error: AppError | None = None, dialog: str | None = None,
                  values: dict | None = None, status_code: int = 200):
    valid_batch_id(bid)
    valid_summary_id(sid)
    context = _batch_context(request, bid)
    run = outputs.summary_run(data(request), bid, sid)
    context.update(run=run, sid=sid, error=error, dialog=dialog, values=values or {},
                   format_markdown=outputs.FORMAT_MARKDOWN, differs_line=model_choice.DIFFERS,
                   batch_sources=len(context["status"].plan.manifest.sources) if context["status"] else None)
    return render(request, "summary.html", context, status_code=status_code)


@router.get("/batches/{bid}/summaries/{sid}")
def summary_page(request: Request, bid: str, sid: str):
    return _summary_page(request, bid, sid)


@router.post("/batches/{bid}/summaries/{sid}/approve")
async def summary_approve(request: Request, bid: str, sid: str):
    valid_batch_id(bid)
    valid_summary_id(sid)
    form = await request.form()
    values = {key: str(form.get(key) or "") for key in ("plan_sha256", "call_limit", "workers")}
    store = data(request)
    try:
        service.write_summary_approval(store, bid, sid, values["plan_sha256"], values["call_limit"])
        service.start_summary_run(store, bid, sid, values["workers"] or service.DEFAULT_WORKERS)
    except AppError as exc:
        return _summary_page(request, bid, sid, error=exc, dialog="approve-summary", values=values,
                             status_code=exc.status_code)
    return redirect(f"/batches/{bid}/summaries/{sid}")


@router.post("/batches/{bid}/summaries/{sid}/stop")
def summary_stop(request: Request, bid: str, sid: str):
    valid_batch_id(bid)
    valid_summary_id(sid)
    try:
        service.stop_summary_run(data(request), bid, sid)
    except AppError as exc:
        return _summary_page(request, bid, sid, error=exc, status_code=exc.status_code)
    return redirect(f"/batches/{bid}/summaries/{sid}")


@router.post("/batches/{bid}/summaries/{sid}/resume")
async def summary_resume(request: Request, bid: str, sid: str):
    valid_batch_id(bid)
    valid_summary_id(sid)
    form = await request.form()
    values = {key: str(form.get(key) or "") for key in ("call_limit", "workers")}
    try:
        service.resume_summary_run(data(request), bid, sid, values["workers"] or service.DEFAULT_WORKERS,
                                   values["call_limit"] or None)
    except AppError as exc:
        return _summary_page(request, bid, sid, error=exc, values=values, status_code=exc.status_code)
    return redirect(f"/batches/{bid}/summaries/{sid}")


@router.get("/batches/{bid}/summaries/{sid}/progress.json")
def summary_progress(request: Request, bid: str, sid: str):
    valid_batch_id(bid)
    valid_summary_id(sid)
    run = outputs.summary_run(data(request), bid, sid)
    return JSONResponse(run.progress_json(), headers={"Cache-Control": "no-store"})


@router.get("/batches/{bid}/summaries/{sid}/downloads/{name}")
def summary_download(request: Request, bid: str, sid: str, name: str):
    valid_batch_id(bid)
    valid_summary_id(sid)
    kind, payload, filename, media_type = outputs.summary_download(data(request), bid, sid, name)
    if kind == "file":
        return FileResponse(payload, media_type=media_type, filename=filename, headers=DOWNLOAD_HEADERS)
    return Response(payload, media_type=media_type, headers=_attachment(filename))
