# Task 10 - Optimized model requests

Status: Complete. Offline acceptance and one independent review finished.

Keep baseline requests and the production models and efforts as defaults.
Freeze an opt-in optimized layout and provider caching policy in batch and
summary plans. Check it at dispatch, including repairs and worker calls.
Separate trusted fixed instructions from per-call data, compact model-facing
JSON and preserve every evidence and interpretation rule. Keep private,
independent CLI sessions, existing billing routes and bounded API requests.
Deliver verified native Markdown directly when it fits. Keep supported read
routes and reject unsupported requests without sending them. Separately make
the firm-page outlook period depend on the sources in both modes.
Do not reuse results across summary runs.

## Focused acceptance

Use synthetic fixtures and fake transports. Compare reusable prefixes across
documents and changed instructions, check literal source placeholders,
independent checker inputs, JSON round trips, repairs, records, authorization
and the baseline. Inspect both subscription and API request shapes, cache
controls, endpoint restrictions, page mapping and usage. Check Markdown
identity, hashes, byte fidelity, limits and fallback, the source-driven
period and operator controls. Measure prompt and common prefix bytes offline.
Run one targeted selection with `.venv/bin/python -B -m pytest -q -p no:cacheprovider`
and rerun only failed nodes. Get one independent review of the integrated
changes. Verify fixes only with failed cases or new focused regressions.
No broad, package, private or live checks. Cache hits, savings and quality
require separate live validation.

## Evidence

On 2026-12-12 the project pins and installed SDKs matched at anthropic
2.20.0 and openai 3.66.0. CLI versions checked offline were Claude Code
2.1.337 and Codex 0.172.0. See the [route details and provider
references](../README.md#optimized-requests).

The initial focused selection passed 16 of 17 cases. One checker measurement
assertion used different capitalization and line breaks from the current
prompt. Only that test reran after correcting the expectations and passed.
The 12 new cases are in `test_prompt_layout.py`, `test_claude_cache.py`,
`test_gpt_cache.py` and `test_optimized_requests.py`. Five existing cases
covered baseline plans, both API image requests, a private CLI document
read and frozen dispatch settings.

The independent review identified two issues. A source could mimic the
headings around rolling notes. Optimized requests now encode moved values
as named JSON fields. A document's stated period could be lost before the
firm page. Both digest layouts now ask for explicit horizons in the theme
points. Two new focused regressions passed for forged headings in initial
and repair requests and for period guidance in both stages. The initial
selection was not repeated.

## Offline measurement

Two synthetic checker requests used 27,929 and 27,931 UTF-8 bytes in
baseline mode. Before review the optimized sizes were 27,865 and 27,867
and the common prefix grew from 11,383 to 26,687 bytes. The reusable
instructions alone occupied 26,644 bytes.

The final sizes are **27,869 and 27,871 bytes**, with **26,683 common
prefix bytes**, calculated from the measured requests. The JSON wrapper
uses two fewer bytes and escapes six line breaks per ledger. Its opening
before the first differing value is four bytes shorter. The instruction
length is unchanged. These are logical prompts before transport formatting
and attachments. No token, cost or subscription savings were measured.
