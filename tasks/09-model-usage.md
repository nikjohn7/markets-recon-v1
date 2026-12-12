# Task 09 - Model usage and prompt-cache reporting

Status: Complete. Focused acceptance and two independent reviews finished.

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

A second review on 2026-12-12 led to five more fixes. Dashboard status gives
its cached record metadata only to the status, unit, publication and summary
checks that ask for it and read only those fields; every other reader, such
as group resolution, gets the full saved record. The usage report takes the
cache-write count from the saved record for every older GPT outcome that
lacks one, including calls from a reconciliation interrupted mid-run that
status does not otherwise check; the ledger is unchanged. The home page
reuses record metadata without displacing the caches that overview and
summary polling rely on, and builds no usage report. The usage report no
longer has a local-reuse count, which was never calculated and always showed
zero. A GPT report whose token counts are all zero is again unknown usage in
both subscription and API modes, so this task makes no interpretation change.
A cache-write count alone no longer turns invalid GPT token counts into
known usage, so the record keeps its reason for the missing counts.
Three new regressions in `test_batch_dispatch.py` and updated cases in
`test_usage_tokens.py`, `test_usage_report.py` and `test_app_usage.py` cover
these. One combined focused run of the affected usage, dispatch, app,
transport and recording tests passed 56 tests. The cache-write change then
ran with its new case in `test_usage_tokens.py` and the related dispatch and
API nodes, and all 6 passed. A final cleanup made the dashboard's batch and summary
views pass the listing option straight through; the 4 app usage and workflow
tests passed.

No full suite, installed-package check, private parity check, live model call
or browser run was performed. Status remains available for readable historical
plans. The engine fingerprint changed, so start and resume still require plans
frozen with matching code. Internal subscription turns have no reliable split.
