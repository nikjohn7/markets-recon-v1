from marketsrecon import llm
from marketsrecon.usage import Usage
from marketsrecon.usage_tokens import normalize_usage


def test_claude_input_adds_reported_cache_components():
    assert normalize_usage("claude", {
        "input_tokens": 100.0,
        "cache_read_input_tokens": 60,
        "cache_creation_input_tokens": 40,
        "output_tokens": 12,
    }, 0.02) == Usage(
        input_tokens=200, uncached_input_tokens=100, cache_read_tokens=60,
        cache_write_tokens=40, output_tokens=12, provider_reported_cost_usd=0.02,
    )

    assert normalize_usage("claude", {
        "input_tokens": 100,
        "cache_read_input_tokens": 0,
    }, None) == Usage(uncached_input_tokens=100, cache_read_tokens=0)


def test_gpt_input_and_output_include_reported_cache_and_reasoning():
    assert normalize_usage("codex", {
        "input_tokens": 200,
        "cached_input_tokens": 60,
        "cache_write_tokens": 40,
        "output_tokens": 55,
        "reasoning_output_tokens": 15,
        "total_tokens": 255,
    }, None) == Usage(
        input_tokens=200, uncached_input_tokens=100, cache_read_tokens=60,
        cache_write_tokens=40, output_tokens=55, reasoning_tokens=15,
    )

    assert normalize_usage("codex", {
        "input_tokens": 100,
        "cached_input_tokens": 0,
        "output_tokens": 0,
    }, None) == Usage(input_tokens=100, uncached_input_tokens=100, cache_read_tokens=0, output_tokens=0)

    assert normalize_usage("codex", {
        "input_tokens": 100,
        "cache_write_tokens": 40,
    }, None) == Usage(input_tokens=100, cache_write_tokens=40)


def test_usage_preserves_genuine_zero_and_leaves_invalid_counts_unknown():
    assert normalize_usage("claude", {
        "input_tokens": 0,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
        "output_tokens": 0,
    }, 0) == Usage(
        input_tokens=0, uncached_input_tokens=0, cache_read_tokens=0,
        cache_write_tokens=0, output_tokens=0, provider_reported_cost_usd=0,
    )

    record = {}
    llm._record_usage(record, "codex", {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0})
    assert record["usage"] is None
    assert normalize_usage("codex", record["usage"], 0.03) == Usage(provider_reported_cost_usd=0.03)
    llm._record_usage(record, "codex", {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0},
                      {"prompt_tokens": 0, "prompt_tokens_details": {"cache_write_tokens": 0}})
    # An all-zero API reply is also unknown; a reported cache write does not make it known.
    assert record["usage"] is None and "unknown" in record["usage_reason"]
    assert record["raw_provider_usage"]["prompt_tokens"] == 0
    llm._record_usage(record, "codex", {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0},
                      {"prompt_tokens": 0, "prompt_tokens_details": {"cache_write_tokens": 7}})
    assert record["usage"] is None and "unknown" in record["usage_reason"]
    # A valid write count alone does not hide invalid token counts or their reason.
    for usage, raw in (
        ({"input_tokens": -1}, {"prompt_tokens": -1, "prompt_tokens_details": {"cache_write_tokens": 7}}),
        ({"input_tokens": -1, "cache_write_input_tokens": 7}, None),
    ):
        record = {}
        llm._record_usage(record, "codex", usage, *(() if raw is None else (raw,)))
        assert record["usage"] is None
        assert record["usage_reason"] == "provider did not report valid token usage"

    assert normalize_usage("claude", {
        "input_tokens": True,
        "cache_read_input_tokens": -1,
        "cache_creation_input_tokens": 3.5,
        "output_tokens": float("inf"),
    }, float("nan")) == Usage()

    assert normalize_usage("codex", {
        "input_tokens": 100,
        "cached_input_tokens": 75,
        "cache_write_tokens": 30,
        "output_tokens": 12,
        "reasoning_output_tokens": 15,
    }, -1) == Usage(input_tokens=100, output_tokens=12)

    assert normalize_usage("codex", {
        "input_tokens": 100,
        "cached_input_tokens": 75,
        "cache_write_tokens": 3.5,
    }, True) == Usage(input_tokens=100, cache_read_tokens=75)
