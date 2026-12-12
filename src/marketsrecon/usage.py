"""Shared status contract for observed usage, independent of billing and call limits."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class Usage:
    """One attempt's measurements or sums of reported values. Missing fields stay unknown."""

    input_tokens: int | None = None
    uncached_input_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    provider_reported_cost_usd: float | None = None


@dataclass(frozen=True, slots=True)
class UsageTotals(Usage):
    requests: int = 0
    pending_reservations: int = 0
    unknown_requests: int = 0
    partial_requests: int = 0
    reported_counts: dict[str, int] = field(default_factory=dict)
    cache_read_percent: float | None = None


@dataclass(frozen=True, slots=True)
class UsageGroup:
    provider: str
    access_mode: str
    totals: UsageTotals
    model: str | None = None
    stage: str | None = None


@dataclass(frozen=True, slots=True)
class UsageReport:
    totals: UsageTotals = field(default_factory=UsageTotals)
    by_stage: tuple[UsageGroup, ...] = ()
    by_model: tuple[UsageGroup, ...] = ()
    by_provider: tuple[UsageGroup, ...] = ()
    locally_reused_items: int = 0
