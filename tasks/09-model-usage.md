# Task 09 - Model usage and prompt-cache reporting

Status: Complete. Focused acceptance and one independent review finished.

Report model requests, provider token counts and reported costs from the
existing ledgers. Keep extraction (including grouping and reconciliation)
and each summary run separate. Show totals, stages, access routes and models
in status and a compact overview with technical details in the dashboard.
Preserve unknown counts, recorded zeros, historical records and verification.
Keep local reuse separate from requests. Leave dispatch, prompts, provider
settings and caching unchanged.

## Focused acceptance

Use synthetic records and fake runners only. Check Claude's additive input
components and GPT's inclusive totals, including cache writes and reasoning.
Check unknown, partial and zero reports, weighted percentages, failed attempts,
retries, repairs and resume. Check batch and summary isolation, dashboard and
terminal figures, and unchanged provider requests and prompt text.

Run one targeted selection with `.venv/bin/python -B -m pytest -q -p no:cacheprovider`.
Rerun only failing nodes. Get one independent review and verify any necessary
fix with a failing node or new focused regression only.

## Outcomes

On 2026-12-12, the initial targeted invocation passed all 12 selected tests.
The eight new cases in `test_usage_tokens.py`, `test_usage_report.py` and
`test_app_usage.py` covered both accounting schemes, weighted totals, missing
data, pending and failed attempts, retries and repairs, interrupted and resumed
summaries through firm pages, separate CLI reports and dashboard rendering.
Dashboard polling reused unchanged record metadata and detected a changed
artifact. The four existing cases covered an interrupted ledger update, both
API request shapes and Codex CLI unmeasured turns. Prompt files and provider
request construction are unchanged.

The independent review identified five issues. Status now checks completed
calls in active work and grouping against their saved attempts. GPT accounting
captures CLI cache writes, including historical metadata, and handles an
omitted API write count that the SDK represents as null. Dashboard status
retains metadata by batch to avoid evicting records during a large sequential
scan and includes summaries planned at the terminal.

Only the new regression in `test_batch_dispatch.py` ran after review. It
passed, covering omitted API writes, current and historical CLI writes and
rejection of a changed ledger during processing. Large-batch eviction and
the terminal-created summary listing were inspected without a runtime check.

No full suite, installed-package check, private parity check, live model call
or browser run was performed. Status remains available for readable historical
plans. The engine fingerprint changed, so start and resume still require plans
frozen with matching code. Internal subscription turns have no reliable split.
