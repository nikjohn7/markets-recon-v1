# Markets Recon V1 - State

_Last updated: 2026-12-11_

## Current State

V1 uses a Python 3.11 engine with a locked 396-leaf taxonomy. The shared batch
service and operator CLI freeze plans, authorize dispatch, process Markdown
with optional paired PDFs, and resume from verified checkpoints for standalone
sources and companion groups. The service reconciles the whole batch and
publishes validated authoritative results and optional CSV/XLSX exports.
New plans use plan schema version 2 and freeze the production profile: stage
models, whole-document text layout, the revised qualifier prompt with its
visual check, and model-assisted near-leaf batch reconciliation under the
plan's authorization and call limit. Plans frozen by an earlier engine
version fail explicitly. Model calls run through a CLI transport that gives
each call a private working folder, an allowlisted environment, and a stdin
prompt, sends scoped PDFs to Claude and labelled page images to Codex,
guards request sizes, checks provider output, and retries rate limits within
the call's attempt budget.

Batch plans can select API access per model family. In API mode Claude steps
use the Anthropic Messages API and GPT steps use an OpenAI-compatible HTTPS
endpoint. The summary command selects Claude access independently.
API calls read keys from the environment, attach page images
and use the same runner interface, call limits and resume. Resolving companion
notes with `group resolve` requires the subscription CLIs. API-only setups
can specify groups in the source CSV's `group` column.

Start and resume use `--workers N` (default 3). With `--workers 1`, the
coordinator processes units one at a time in its own process. With N greater
than one, up to N units run at once in separate worker processes. In both modes,
the coordinator holds the writer lock, reserves every call against the
cumulative limit, and seals every checkpoint.
After all units finish, reconciliation and any selected export run once in
manifest order.
The batch service also runs a separately authorized follow-on summary run that
produces per-source digests and, if selected, firm pages and a Word binder
from the verified results of a batch that completed or partially failed with
its outputs ready. It has its own plan, approval, call limit, receipts,
and resume, and never repeats extraction. Its digests and firm pages use the same
`--workers` option. Stage-level engine commands are also available.

## Recent Changes

- 2026-12-11: Updated [model access](tasks/05-model-access.md) after review. GPT endpoints require HTTPS, malformed model ID pairs fail during plan loading, and structured unknown-model errors stop the unit. The summary command offers only Claude access. Both transports share file verification and size checks. All 19 focused tests passed before the final change to disable API redirects, which was reviewed by inspection.
- 2026-12-11: Implemented [model access](tasks/05-model-access.md). Plans freeze `subscription` (default, unchanged) or `api` access for Claude and GPT steps, the GPT base URL and per-stage provider model IDs; default plans keep their content and hash. API mode uses the pinned `anthropic` and `openai` SDKs, reads keys only from the environment, fails before any call when a key is missing, attaches page images, and retries a 429 or 5xx, including an overloaded Claude stream, by the existing rate-limit rule. Independent review found no key leak or mode mix-up; its error-handling findings were fixed. All 1,573 tests and 661 subtests passed, along with the installed-package check. A live API-mode run over the five reference documents needs separate owner approval.
- 2026-12-11: Fixed three issues in [parallel processing](tasks/04-parallel-units.md). A stop during CLI launch now waits for process group registration. Invalid worker counts fail before the writer records an attempt. The proposed limit now covers the maximum number of flagged PDF chunks, including separate runs. All 1,568 tests and 661 subtests passed, along with the installed-package check and 24 private parity checks.
- 2026-12-11: Implemented [parallel processing units](tasks/04-parallel-units.md). `--workers 1` runs extraction units, digests, and firm pages in the coordinator. Higher counts (default 3) use separate worker processes. The coordinator reserves every call against the cumulative limit. Attempts record the worker count and status shows it. Results match a one-worker run. Interrupts stop every worker, and resume reuses sealed units. If a worker is killed at the end of the grace period, the coordinator stops its registered CLI process groups. Independent review led to three coordinator fixes. The first full run's failures came from counting chunks in unreadable synthetic text. Counting that text as one chunk fixed the failures. All 334 tests in the affected files passed, followed by a clean full run of 1,552 tests and 661 subtests.
- 2026-12-11: Resolved automated review of the production defaults branch. The Codex transport now passes the screened `CODEX_HOME`, whole-document reads use the 32,000-token read reserve, near-leaf merges must name a member row's leaf so a bad label is repaired, and the shared-evidence model default applies only to Codex. Recorded call settings now include the rate-limit policy, the binder verifier rejects Sources links without a destination, and narrow page images widen to fit their label. 1,546 tests pass.
- 2026-12-11: Implemented [production defaults and model transport](tasks/03-production-defaults.md). New plans (schema version 2) freeze the production profile, including whole-document layout, the revised qualifier prompt, and near-leaf reconciliation counted against the batch call limit. The CLI transport adds scoped PDFs, labelled page images, size guards, provider output checks, and rate-limit retries. Incomplete checker, arbiter, shared-evidence, and near-leaf responses now trigger repairs, and the binder formats Markdown by default and is verified before sealing. Independent review of the transport, batch service and engine, and profile parity was resolved in code or recorded as deliberate differences. 1,538 tests pass.
- 2026-12-11: Specified the [production defaults and model transport](tasks/03-production-defaults.md) brief: the reviewed production profile as the batch service default, a page-aware model transport, and model-assisted near-leaf reconciliation under the plan's authorization.
- 2026-12-11: Completed batch summaries and binder. Summary plans bind to a completed batch, digest each included source from its verified unit, and write firm pages and a binder built only from verified pages. Summary runs and batch processing exclude each other. Independent review fixes cover recovery of sealed items, summary error wording, and checked paths when naming running summaries. 1,348 tests pass.
- 2026-12-10: Specified the [batch summaries and binder](tasks/02-batch-summaries.md) brief: a separately authorized follow-on summary run over a completed batch, with its own records area so sealed batch checkpoints stay verifiable.
- 2026-12-10: Added the resumable batch service and operator CLI. Verified a 105-source synthetic batch against the standalone engine and checked interruption recovery, authorization, and publication. The private engine parity check passed (24 passed, 0 failed). An interrupt during output parsing now keeps the attempt record and completes its reservation.
- 2026-12-10: Defined the client handoff history audit, documented scans for staged changes and commit messages, and used external job paths in the export examples.
- 2026-12-10: Specified per-group batch recovery, separately authorized group-note resolution, frozen dispatch settings, and receipt checks before binding.
- 2026-12-10: Seeded the reviewed engine and added the app plan, shared agent guidance, and first implementation brief.

## Next / Open

The [production defaults and model transport](tasks/03-production-defaults.md)
brief is complete, and its private engine parity check passed (24 passed, 0 failed).
The [parallel processing units](tasks/04-parallel-units.md) and
[model access](tasks/05-model-access.md) briefs are complete. A live API-mode
run over the five reference documents is a separate owner-approved step.
Next are the app worker and dashboard. Provider, deployment, and analyst
workflow decisions remain open in the [product plan](PRODUCT_PLAN.md).
