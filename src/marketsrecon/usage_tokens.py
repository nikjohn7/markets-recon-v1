"""Normalize token counts from a recorded model attempt."""
from __future__ import annotations

from sys import float_info

from marketsrecon.usage import Usage


def _token_count(value: object) -> int | None:
    if type(value) is int and value >= 0:
        return value
    if type(value) is float and value >= 0 and value.is_integer():
        return int(value)
    return None


def _reported_cost(value: object) -> float | None:
    if type(value) in (int, float) and 0 <= value <= float_info.max:
        return float(value)
    return None


def normalize_usage(engine: str, usage: dict | None, cost: int | float | None) -> Usage:
    """Use the recorded counts, including the ledger's decision that usage is unknown."""
    reported_cost = _reported_cost(cost)
    if not isinstance(usage, dict):
        return Usage(provider_reported_cost_usd=reported_cost)

    input_tokens = _token_count(usage.get("input_tokens"))
    output_tokens = _token_count(usage.get("output_tokens"))
    if engine == "claude":
        # Claude reports ordinary input, cache reads and cache writes separately.
        cache_read = _token_count(usage.get("cache_read_input_tokens"))
        cache_write = _token_count(usage.get("cache_creation_input_tokens"))
        input_total = None
        if input_tokens is not None and cache_read is not None and cache_write is not None:
            input_total = input_tokens + cache_read + cache_write
        return Usage(
            input_tokens=input_total,
            uncached_input_tokens=input_tokens,
            cache_read_tokens=cache_read,
            cache_write_tokens=cache_write,
            output_tokens=output_tokens,
            provider_reported_cost_usd=reported_cost,
        )

    if engine == "codex":
        # GPT includes cache counts in input and reasoning in output.
        cache_read = _token_count(usage.get("cached_input_tokens"))
        cache_write = _token_count(usage.get("cache_write_tokens"))
        reasoning = _token_count(usage.get("reasoning_output_tokens"))
        if reasoning is not None and output_tokens is not None and reasoning > output_tokens:
            reasoning = None

        uncached = None
        if input_tokens is not None:
            if cache_read is not None and cache_read > input_tokens:
                cache_read = None
            if cache_write is not None and cache_write > input_tokens:
                cache_write = None
            # Writes are optional. An invalid reported count prevents subtraction.
            if cache_read is not None and ("cache_write_tokens" not in usage or cache_write is not None):
                cached = cache_read + (cache_write or 0)
                if cached <= input_tokens:
                    uncached = input_tokens - cached
                else:
                    cache_read = cache_write = None

        return Usage(
            input_tokens=input_tokens,
            uncached_input_tokens=uncached,
            cache_read_tokens=cache_read,
            cache_write_tokens=cache_write,
            output_tokens=output_tokens,
            reasoning_tokens=reasoning,
            provider_reported_cost_usd=reported_cost,
        )

    return Usage(provider_reported_cost_usd=reported_cost)
