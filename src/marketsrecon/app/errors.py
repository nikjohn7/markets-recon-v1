"""Typed errors the dashboard shows as banners or JSON.

`classify` maps a batch or summary service exception to one of the kinds
below by its type and its message, which the service fixes in code. Fixed
banner text uses the app's fixed wording; service text that the operator
must read exactly (missing key, base URL, other refusals) is kept verbatim.
"""
from __future__ import annotations

from marketsrecon.batch_plan import BatchError
from marketsrecon.batch_store import JobBusy


# kind -> banner style: "info", "warning" or "error".
BANNERS = {
    "busy": "info",
    "summary_running": "info",
    "batch_busy": "info",
    "old_plan": "warning",
    "stale_summary": "warning",
    "call_limit": "warning",
    "missing_key": "error",
    "base_url_changed": "error",
    "not_found": "error",
    "invalid": "error",
    "service": "error",
}

BUSY_TITLE = "This batch is busy right now."
BUSY_DETAIL = "Try again in a moment, or when the current run finishes."
SUMMARY_RUNNING_TITLE = "A summary is being written."
SUMMARY_RUNNING_DETAIL = "The batch can't resume until it finishes."
BATCH_BUSY_TITLE = "The batch is busy."
BATCH_BUSY_DETAIL = "Summaries wait until it is free."
OLD_PLAN_TITLE = "This batch was set up by an older version of the app."
OLD_PLAN_DETAIL = "Start a new batch."
STALE_SUMMARY_TITLE = "This summary is out of date."
STALE_SUMMARY_DETAIL = "The batch results changed; start a new summary."
REFUSED_TITLE = "Nothing was sent to the models."
KEYS_NOTE = "Keys are read from this computer's settings. They are never shown or stored."


class AppError(Exception):
    """A refusal shown to the operator: a banner on HTML pages, JSON for `.json` routes."""

    def __init__(self, kind: str, title: str, message: str = "", status_code: int = 409):
        if kind not in BANNERS:
            raise ValueError(f"unknown error kind: {kind}")
        super().__init__(message or title)
        self.kind = kind
        self.title = title
        self.message = message
        self.status_code = status_code

    @property
    def banner(self) -> str:
        """The banner style for this kind: info, warning or error."""
        return BANNERS[self.kind]

    def as_json(self) -> dict:
        return {"error": self.kind, "title": self.title, "message": self.message}


def not_found(what: str = "This page does not exist.") -> AppError:
    return AppError("not_found", "Not found.", what, 404)


def invalid(message: str, title: str = "Check the form.") -> AppError:
    return AppError("invalid", title, message, 400)


def busy() -> AppError:
    return AppError("busy", BUSY_TITLE, BUSY_DETAIL, 409)


def classify(exc: BaseException) -> AppError:
    """Map a service exception to an `AppError`; an `AppError` is returned unchanged."""
    if isinstance(exc, AppError):
        return exc
    text = str(exc)
    if isinstance(exc, JobBusy) or "Batch job is busy" in text:
        if "A summary run for this batch is running" in text:
            return AppError("summary_running", SUMMARY_RUNNING_TITLE, SUMMARY_RUNNING_DETAIL, 409)
        if "Batch job is busy" in text or "Cannot plan the summary while the batch" in text:
            return AppError("batch_busy", BATCH_BUSY_TITLE, BATCH_BUSY_DETAIL, 409)
        return busy()
    if "Cannot plan the summary while the batch or summary run is active" in text:
        return AppError("batch_busy", BATCH_BUSY_TITLE, BATCH_BUSY_DETAIL, 409)
    if "frozen by an earlier engine version" in text:
        return AppError("old_plan", OLD_PLAN_TITLE, OLD_PLAN_DETAIL, 409)
    if "Summary plan is stale" in text:
        return AppError("stale_summary", STALE_SUMMARY_TITLE, STALE_SUMMARY_DETAIL, 409)
    if "API model access needs" in text and "in the environment" in text:
        return AppError("missing_key", REFUSED_TITLE, text, 409)
    if "OPENAI_BASE_URL differs from the plan's frozen GPT base URL" in text:
        return AppError("base_url_changed", REFUSED_TITLE, text, 409)
    if "call limit exhausted" in text:
        return AppError("call_limit", "The safety cap on model requests was reached.", text, 409)
    if isinstance(exc, (BatchError, OSError, ValueError)):
        return AppError("service", "Request refused.", text, 409)
    return AppError("service", "Request failed.", text or type(exc).__name__, 500)
