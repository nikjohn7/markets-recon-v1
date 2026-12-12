"""Summarize observed model usage from a job's verified call snapshot."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import fields

from marketsrecon.api_transport import ANTHROPIC, OPENAI_COMPATIBLE
from marketsrecon.batch_dispatch import CallRecord, usage_call
from marketsrecon.batch_plan import BatchPlan
from marketsrecon.batch_store import JobStore
from marketsrecon.model_access import API, SUBSCRIPTION, ModelAccess
from marketsrecon.summary_plan import SummaryPlan
from marketsrecon.usage import Usage, UsageGroup, UsageReport, UsageTotals
from marketsrecon.usage_tokens import normalize_usage


_FIELDS = tuple(item.name for item in fields(Usage))
_TOKEN_FIELDS = tuple(name for name in _FIELDS if name != "provider_reported_cost_usd")
_CORE_FIELDS = ("input_tokens", "cache_read_tokens", "output_tokens")
_API_PROVIDERS = {"claude": ANTHROPIC, "codex": OPENAI_COMPATIBLE}


def _totals(entries: Sequence[Usage | None]) -> UsageTotals:
    """Each entry is a recorded outcome, or None for a pending reservation."""
    reported = {name: [] for name in _FIELDS}
    requests = unknown = partial = 0
    for usage in entries:
        if usage is None:
            continue
        requests += 1
        for name, values in reported.items():
            value = getattr(usage, name)
            if value is not None:
                values.append(value)
        if all(getattr(usage, name) is None for name in _TOKEN_FIELDS):
            unknown += 1
        elif any(getattr(usage, name) is None for name in _CORE_FIELDS):
            partial += 1

    sums = {name: sum(values) if values else None for name, values in reported.items()}
    counts = {name: len(values) for name, values in reported.items()}
    cache_read_percent = None
    input_tokens = sums["input_tokens"]
    cache_read_tokens = sums["cache_read_tokens"]
    if (counts["input_tokens"] == counts["cache_read_tokens"] == requests
            and input_tokens and cache_read_tokens is not None):
        cache_read_percent = (cache_read_tokens / input_tokens) * 100
    return UsageTotals(
        **sums, requests=requests, pending_reservations=len(entries) - requests,
        unknown_requests=unknown, partial_requests=partial, reported_counts=counts,
        cache_read_percent=cache_read_percent,
    )


def build_usage_report(
    store: JobStore, calls: tuple[CallRecord, ...], plan: BatchPlan | SummaryPlan | None,
    record_stages: Mapping[str, str], *, locally_reused_items: int = 0,
) -> UsageReport:
    """Group each outcome once by its recorded stage and frozen model route."""
    access = (plan.model_access if plan is not None else None) or ModelAccess()
    api_models = {record_stages[stage]: model for stage, model in access.api_models if stage in record_stages}
    entries = []
    by_stage = defaultdict(list)
    by_model = defaultdict(list)
    by_provider = defaultdict(list)
    for call in calls:
        # Group resolution runs before the extraction plan with its own frozen settings.
        engine, model = call.engine, call.model
        mode = SUBSCRIPTION if call.scope == "grouping" else access.mode(engine)
        if mode == API:
            provider = _API_PROVIDERS[engine]
            model = api_models.get(call.stage, model)
        else:
            provider = f"{engine}-cli"

        outcome = usage_call(store, call)
        usage = None
        if outcome.status != "reserved":
            usage = normalize_usage(outcome.engine, outcome.usage, outcome.provider_reported_cost_usd)
        entries.append(usage)
        by_stage[call.stage, provider, mode, model].append(usage)
        by_model[provider, mode, model].append(usage)
        by_provider[provider, mode].append(usage)

    return UsageReport(
        totals=_totals(entries),
        by_stage=tuple(
            UsageGroup(provider, mode, _totals(items), model=model, stage=stage)
            for (stage, provider, mode, model), items in sorted(by_stage.items())
        ),
        by_model=tuple(
            UsageGroup(provider, mode, _totals(items), model=model)
            for (provider, mode, model), items in sorted(by_model.items())
        ),
        by_provider=tuple(
            UsageGroup(provider, mode, _totals(items)) for (provider, mode), items in sorted(by_provider.items())
        ),
        locally_reused_items=locally_reused_items,
    )
