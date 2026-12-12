"""Batch overview in every state, Start (approve and start), stop, resume and progress JSON.

The overview reads the service status on every request; Start, stop and
resume call the service and redirect back (POST-redirect-GET). A refused
action renders the overview again with its banner, and the dialog it came
from open, with the user's values kept.

Start fields: plan_sha256, workers ("documents processed at the same time"),
rounds ("on" to run in rounds), round_size (documents per round) and,
optionally, call_limit (the safety cap; the plan's proposed limit when
empty). Resume and Continue take workers and, to raise the cap, call_limit.
"""
from __future__ import annotations

from fastapi import APIRouter, Form, Request

from marketsrecon.app import overview as ov
from marketsrecon.app import service, worker
from marketsrecon.app.errors import (
    BATCH_BUSY_DETAIL, SUMMARY_RUNNING_DETAIL, SUMMARY_RUNNING_TITLE, AppError, busy, classify,
)
from marketsrecon.app.formatting import fmt_int
from marketsrecon.app.storage import valid_batch_id
from marketsrecon.app.web import data, redirect, render, usage_html

router = APIRouter()

# Errors that name the action they refused in their banner title.
_REFUSED_BEFORE_CALLS = frozenset({"missing_key", "base_url_changed"})


def _action_error(exc: BaseException, action: str) -> AppError:
    """The typed error for a refused action; key and base URL refusals name the action."""
    error = classify(exc)
    if error.kind in _REFUSED_BEFORE_CALLS:
        return AppError(error.kind, f"{action} didn't go ahead. Nothing was sent to the models.", error.message,
                        error.status_code)
    return error


def _live_summary(store, bid: str, record: dict) -> bool:
    return any(worker.live_run(store, bid, sid) is not None for sid in record.get("summaries", {}))


def _page_banners(store, bid: str, record: dict, view: service.BatchView, page_state: str) -> list[AppError]:
    """Banners that are part of the page state when it loads (no role)."""
    banners = []
    if not view.running and worker.live_run(store, bid) is not None:
        banners.append(busy())
    if page_state in {"awaiting", "interrupted", "failed"} and _live_summary(store, bid, record):
        banners.append(AppError("summary_running", SUMMARY_RUNNING_TITLE, SUMMARY_RUNNING_DETAIL))
    refusal = view.refusal
    if refusal is not None and not view.running and page_state != "finished" \
            and not (refusal.kind == "call_limit" and view.cause == "call_limit"):
        banners.append(refusal)
    return banners


def render_overview(request: Request, bid: str, *, error: AppError | None = None) -> object:
    """The overview with an action's refusal banner (for actions handled by other routers)."""
    return _render(request, bid, error=error)


def _render(
    request: Request, bid: str, *, error: AppError | None = None, dialog: str | None = None,
    form: dict | None = None,
):
    store = data(request)
    try:
        record, status, view = service.view_batch(store, bid)
    except AppError as exc:
        if exc.kind == "not_found":
            raise
        record = store.batch(bid)
        return render(request, "overview_blocked.html", {
            "bid": bid, "record": record, "error": exc,
            "new_plan": exc.kind == "old_plan",
        }, status_code=error.status_code if error is not None else 200)
    if view.state == "draft":
        return redirect(f"/batches/{bid}/setup")

    frozen = status.plan
    page_state = ov.page_state(view)
    job_dir = store.job_dir(bid)
    grouper = service.grouping_settings(store, bid) if frozen.grouping is not None else None
    panel = ov.plan_panel(frozen, view, grouper)
    results = ov.load_results(job_dir) if page_state == "finished" else None
    rows = [] if page_state == "awaiting" else ov.unit_rows(job_dir, status, view, results)
    counts = ov.unit_counts(rows)
    failed_sources = {source.source_id for source in status.sources if source.status == "failed"}
    # Documents that failed inside finished groups (a group that failed as a whole is listed in the table).
    failed_units = [f"{source.firm}, {source.source}" for source in frozen.manifest.sources
                    if source.source_id in failed_sources]
    finished = ov.finished_summary(view, results, failed_sources) if page_state == "finished" else None
    finished_at = max((attempt.ended_at for attempt in status.attempts
                       if attempt.stage in {"unit", "reconcile", "export"} and attempt.ended_at), default=None)
    form = dict(form or {})
    workers = form.get("workers") or view.workers or ov.WORKERS_DEFAULT
    approve_limit = form.get("call_limit") if dialog == "start" else None
    approve_limit = approve_limit or fmt_int(frozen.proposed_call_limit)
    needs_limit = page_state in {"interrupted", "failed", "paused"} and (
        view.cause == "call_limit" or view.calls_remaining == 0)
    subscription = any(view.model_access.get(family, "subscription") == "subscription" for family in panel["families"])
    rounds_on = form.get("rounds") == "on" if dialog == "start" else subscription
    context = {
        "bid": bid, "record": record, "status": status, "view": view, "active_tab": "overview",
        "page_state": page_state, "panel": panel, "rows": rows, "counts": counts, "states": ov.UNIT_STATES,
        "stages": ov.stepper(status, view, counts) if page_state != "awaiting" else [],
        "live_line": ov.live_line(view), "calls_line": ov.calls_line(view),
        "bar_label": ov.bar_label(view),
        "meta_line": (ov.running_meta(store, bid, view) if page_state == "running"
                      else ov.stopped_meta(store, bid, record, status, view)
                      if page_state in {"interrupted", "failed", "paused"}
                      else None),
        "run_time_line": (ov.run_time_line(ov.run_spans(store, bid, record, status, view), ov.run_time(status, view))
                          if page_state == "finished" else None),
        "finished_at": finished_at,
        "finished": finished, "failed_units": failed_units,
        "interrupted_detail": ov.interrupted_detail(view, counts),
        "page_banners": _page_banners(store, bid, record, view, page_state),
        "action_error": error if dialog in (None, "start") else None,
        "dialog_error": error if dialog not in (None, "start") else None,
        "open_dialog": dialog if dialog != "start" else None, "workers": workers, "approve_limit": approve_limit,
        "rounds_on": rounds_on, "round_size": form.get("round_size") or view.round_size or service.DEFAULT_ROUND_SIZE,
        "subscription": subscription, "technical": ov.technical_details(store, bid, record, status, view, panel),
        "limit_value": form.get("call_limit", "") if dialog == "limit-dialog" else "",
        "needs_limit": needs_limit, "summary_live": page_state == "finished" and _live_summary(store, bid, record),
        "batch_busy_detail": BATCH_BUSY_DETAIL,
        "summary_count": len(record.get("summaries") or {}),
        "can_delete": not view.running and not _live_summary(store, bid, record),
    }
    status_code = error.status_code if error is not None else 200
    return render(request, "overview.html", context, status_code=status_code)


@router.get("/batches/{bid}")
def overview_page(request: Request, bid: str):
    return _render(request, valid_batch_id(bid))


@router.get("/batches/{bid}/progress.json")
def progress(request: Request, bid: str):
    store = data(request)
    bid = valid_batch_id(bid)
    _, status, view = service.view_batch(store, bid)
    payload = ov.progress_json(store, bid, status, view)
    if status is not None:
        payload["usage_html"] = usage_html(request, status.usage)
    return payload


@router.post("/batches/{bid}/approve")
def approve(
    request: Request, bid: str, plan_sha256: str = Form(""), call_limit: str = Form(""),
    workers: str = Form(str(ov.WORKERS_DEFAULT)), rounds: str = Form(""), round_size: str = Form(""),
):
    """Start: write the authorization for the exact plan with the safety cap, then start in the background."""
    bid = valid_batch_id(bid)
    store = data(request)
    try:
        service.parse_workers(workers)
        size = service.parse_round_size(round_size or service.DEFAULT_ROUND_SIZE) if rounds == "on" else None
        limit = call_limit.strip() or service.frozen_plan(store, bid).proposed_call_limit
        service.write_batch_approval(store, bid, plan_sha256, limit)
        service.start_batch(store, bid, workers, round_size=size)
    except Exception as exc:
        error = _action_error(exc, "Start")
        return _render(request, bid, error=error, dialog="start",
                       form={"call_limit": call_limit, "workers": workers, "rounds": rounds, "round_size": round_size})
    return redirect(f"/batches/{bid}")


@router.post("/batches/{bid}/stop")
def stop(request: Request, bid: str):
    bid = valid_batch_id(bid)
    try:
        service.stop_batch(data(request), bid)
    except Exception as exc:
        return _render(request, bid, error=_action_error(exc, "Stop"))
    return redirect(f"/batches/{bid}")


@router.post("/batches/{bid}/resume")
def resume(
    request: Request, bid: str, workers: str = Form(str(ov.WORKERS_DEFAULT)), call_limit: str = Form(""),
):
    bid = valid_batch_id(bid)
    higher = call_limit.strip() != ""
    try:
        service.resume_batch(data(request), bid, workers, call_limit if higher else None)
    except Exception as exc:
        return _render(request, bid, error=_action_error(exc, "Resume"),
                       dialog="limit-dialog" if higher else None,
                       form={"call_limit": call_limit, "workers": workers})
    return redirect(f"/batches/{bid}")

