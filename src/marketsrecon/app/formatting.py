"""Display formats for dates, times, durations, counts and labels, as Jinja filters and globals.

Dates "02 Dec 2026"; date-times "11 Dec 2026, 09:12" (24-hour, server local
time); durations "3 h 05 min", "4 min 18 s", "4 s"; counts "1,412"; job IDs
8 hex characters and plan hashes 12; confidence "71 · Medium"; `—` for a
value that does not exist yet.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from marketsrecon.app.model_choice import label as model_step_label
from marketsrecon.usage import UsageTotals

DASH = "—"
ACCESS_LABELS = {"subscription": "Subscription", "api": "API"}
REVIEW_LABELS = {"none": DASH, "review": "Review", "strong_review": "Strong review"}
VIEW_LABELS = {"O": "Overweight", "N": "Neutral", "U": "Underweight", "?": "Uncertain", "UNCERTAIN": "Uncertain"}


def _when(value) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, (int, float)):
        moment = datetime.fromtimestamp(value, timezone.utc)
    else:
        moment = datetime.fromisoformat(str(value))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone()


def fmt_date(value) -> str:
    """"02 Dec 2026", or `—`."""
    if isinstance(value, date) and not isinstance(value, datetime):
        return value.strftime("%d %b %Y")
    moment = _when(value)
    return moment.strftime("%d %b %Y") if moment else DASH


def fmt_datetime(value) -> str:
    """"11 Dec 2026, 09:12" in server local time, or `—`."""
    moment = _when(value)
    return moment.strftime("%d %b %Y, %H:%M") if moment else DASH


def fmt_time(value) -> str:
    """"09:12" in server local time, or `—`."""
    moment = _when(value)
    return moment.strftime("%H:%M") if moment else DASH


def fmt_duration(value) -> str:
    """Seconds (or a timedelta) as "3 h 05 min", "4 min 18 s" or "4 s"; `—` for None."""
    if value is None:
        return DASH
    seconds = int(value.total_seconds() if isinstance(value, timedelta) else value)
    seconds = max(0, seconds)
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours} h {minutes:02d} min"
    if minutes:
        return f"{minutes} min {secs} s"
    return f"{secs} s"


def elapsed(start, end=None) -> float | None:
    """Seconds between two timestamps (end defaults to now); None if start is missing."""
    first = _when(start)
    if first is None:
        return None
    last = _when(end) or datetime.now(timezone.utc)
    return (last - first).total_seconds()


def fmt_int(value) -> str:
    """"1,412", or `—`."""
    if value is None:
        return DASH
    return f"{int(value):,}"


def short_job(value) -> str:
    """First 8 hex characters of a job ID."""
    return value[:8] if value else DASH


def short_hash(value, length: int = 12) -> str:
    """First 12 hex characters of a plan or content hash."""
    return value[:length] if value else DASH


def dash(value) -> str:
    """`—` for None or an empty string; otherwise the value."""
    return DASH if value is None or value == "" else value


def band(score) -> str | None:
    """High 75-100, Medium 50-74, Low below 50."""
    if score is None:
        return None
    return "High" if score >= 75 else "Medium" if score >= 50 else "Low"


def fmt_confidence(score) -> str:
    """"71 · Medium", or `—`."""
    if score is None:
        return DASH
    return f"{int(round(score))} · {band(score)}"


def access_label(mode) -> str:
    """"Subscription" or "API"."""
    return ACCESS_LABELS.get(mode, dash(mode))


def access_line(access: dict | None) -> str:
    """"Claude: Subscription. GPT: API." from a `batch_plan.access_in_use` dict."""
    access = access or {}
    return f"Claude: {access_label(access.get('claude', 'subscription'))}. GPT: {access_label(access.get('gpt', 'subscription'))}."


def review_label(status) -> str:
    return REVIEW_LABELS.get(status, dash(status))


def view_label(view) -> str:
    return VIEW_LABELS.get(view, dash(view))


def plural(count, singular: str, plural_form: str | None = None) -> str:
    """"1 unit", "98 units", with thousands separators."""
    word = singular if count == 1 else (plural_form or singular + "s")
    return f"{fmt_int(count)} {word}"


def usage_metric(totals: UsageTotals, field: str) -> str:
    """Distinguish a known subtotal, an explicit zero and an unknown measure."""
    value = getattr(totals, field)
    if value is None:
        return "Unknown"
    if field == "cache_read_percent":
        if 0 < value < 0.1:
            return "<0.1%"
        if 99.9 < value < 100:
            return ">99.9%"
        return f"{value:.1f}%"
    if field == "provider_reported_cost_usd":
        label = "<$0.000001" if 0 < value < 0.000001 else f"${value:,.6f}".rstrip("0").removesuffix(".")
    else:
        label = fmt_int(value)
    reported = totals.reported_counts.get(field, 0)
    return f"{label} (partial)" if reported < totals.requests else label


def usage_stage(stage: str) -> str:
    return model_step_label({"visual_verifier": "quote_visual", "shared_evidence": "evidence",
                             "reconcile_nearleaf": "reconcile", "group_resolver": "grouper"}.get(stage, stage))


def usage_provider(provider: str) -> str:
    return {"anthropic": "Anthropic", "openai": "OpenAI", "openai_compatible": "OpenAI-compatible",
            "claude-cli": "Claude CLI", "codex-cli": "Codex CLI"}.get(provider, provider)


FILTERS = {
    "date": fmt_date, "datetime": fmt_datetime, "time": fmt_time, "duration": fmt_duration,
    "count": fmt_int, "short_job": short_job, "short_hash": short_hash, "dash": dash,
    "confidence": fmt_confidence, "band": band, "access": access_label, "access_line": access_line,
    "review_label": review_label, "view_label": view_label,
    "usage_stage": usage_stage, "usage_provider": usage_provider,
}
GLOBALS = {"DASH": DASH, "plural": plural, "elapsed": elapsed, "usage_metric": usage_metric}


def register(environment) -> None:
    """Add the filters and globals to a Jinja environment."""
    environment.filters.update(FILTERS)
    environment.globals.update(GLOBALS)
