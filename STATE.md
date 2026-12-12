# Markets Recon V1 - State

_Last updated: 2026-12-12_

## Current State

V1 uses a Python 3.11 engine with a locked 396-leaf taxonomy. The shared batch
service and operator CLI freeze plans, authorize dispatch, process Markdown
with optional paired PDFs, and resume from verified checkpoints for standalone
sources and companion groups. The service reconciles the whole batch and
publishes validated authoritative results and optional CSV/XLSX exports.
New plans use plan schema version 2 and freeze the production profile: stage
models, whole-document text layout, the revised qualifier prompt with its
visual check, and model-assisted near-leaf batch reconciliation under the
plan's authorization and call limit. Start and resume require matching
engine hashes. Model calls run through a CLI transport that gives
each call a private working folder, an allowlisted environment, and a stdin
prompt, sends scoped PDFs to Claude and labelled page images to Codex,
guards request sizes, checks provider output, and retries rate limits within
the call's attempt budget.

Batch plans can select API access per model family. In API mode Claude steps
use the Anthropic Messages API and GPT steps use an OpenAI-compatible HTTPS
endpoint. Summary runs choose access independently.
API calls read keys from the environment, attach page images
and use the same runner interface, call limits and resume.
The production profile is the default, and the dashboard can give each
step, and each summary stage, a model family, model and effort. The service
checks every step's model against its family and access mode, asks for
access only for families that some step uses, and stops the whole job as
interrupted when a provider refuses a key, account or model. Resolving companion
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

The [dashboard](tasks/06-dashboard.md) (`python -m marketsrecon.app
--data-dir DIR`) is a single-user FastAPI app over the same services,
written in plain terms for finance users ([simple dashboard](tasks/08-simple-dashboard.md)).
A batch starts from one upload of the CSV and its files (or a folder or
zip); HTML pages become PDFs at upload. Batches can run in rounds of
documents that pause for Continue, and batches and summaries can be deleted. It
listens on localhost by default and has no login. It keeps uploads, job
directories, approvals, background run records and a JSON batch registry
in a data directory outside the checkout. Start, resume, grouping and
summary runs run in a separate worker process, and Stop interrupts it as
Ctrl-C does. Pages read the service's own status. Results are read-only.
Pages and documents are served only from frozen inputs, and downloads only
from verified outputs.

Batch and summary status expose separate [model usage](tasks/09-model-usage.md)
reports. The dashboard shows request counts, input, cache reads, output
and the share of input reused, with details by step, provider and model.

Batch and summary plans default to baseline requests. The optional
[optimized layout](tasks/10-optimized-requests.md) separates fixed
instructions, compacts JSON and supports verified inline Markdown digests
on Claude and GPT. Provider cache hits and savings need live validation.

## Recent Changes

- 2026-12-12: Added [optimized model requests](tasks/10-optimized-requests.md). All 17 selected cases passed after correcting the measurement test. One independent review led to JSON framing for variable text and explicit period guidance for digests. Only the two new regressions ran after review and both passed. Firm pages use the sources' outlook periods in both modes.

- 2026-12-12: Completed [model usage reporting](tasks/09-model-usage.md) for subscription and API access. All 12 selected synthetic tests passed. One independent review led to fixes for active record verification, GPT cache writes and dashboard refreshes. Only the new regression ran afterward and passed. A second review led to five more fixes: cached dashboard metadata goes only to status checks that opt in, older GPT cache writes are recovered for every outcome, the home page no longer evicts polled batch caches, the unused local-reuse count is removed, all-zero GPT usage is unknown again in API mode, and a cache-write count alone no longer makes invalid GPT usage look known. Focused runs passed 56 and then 6 tests. No broad, installed-package, private or live checks were run. Start and resume require matching engine hashes.
- 2026-12-12: Implemented the [simple dashboard](tasks/08-simple-dashboard.md). One upload takes the CSV with its files, a dropped folder or a zip, matched by file name; the batch name defaults to the CSV name and date. HTML pages are rendered to PDF once at upload and become a row's paired PDF, or a PDF source when they are its only file; the batch service now accepts a PDF `local_file`. Start and resume take a round size (`--documents-per-round` in the terminal): each run processes one round and pauses, and reconciliation runs once after the last round. The dashboard defaults to rounds of 36 documents with subscription access. Review and start replaces approval, the safety cap sits under Advanced, and identifiers sit under Technical details. The models table always shows, with Recommended settings, All Claude and All GPT applied in the page, GPT lists in both access modes and step tips. Summaries start from one form with generated IDs. Batches and summaries can be deleted, refused while running. Rows open their item, the home page has a setup check and steps, and every page uses plain terms. The four focused tests pass; the single full run passed 1,597 tests and 661 subtests; the installed-package check passed. Independent review found that PDF-only rows failed unit verification; that is fixed and the upload test now processes one. Plans frozen before this change cannot resume after it.

- 2026-12-11: Implemented [model choice per step](tasks/07-model-choice.md). The dashboard's new batch and new summary pages offer the production profile (the default) or custom per-step family, model and effort. Model lists show only models valid for the family and access mode: the Claude list, the Codex CLI models, or a free-text provider ID for GPT by API. The service rejects a model of the wrong family before approval and asks for access only for families in use, so an all-GPT plan never needs Claude access. A provider refusal, or a missing subscription CLI, now stops the whole job at once as interrupted with the message, with no document failures; with several workers only the calls already in flight finish. Default plans are unchanged. The four focused tests pass. The single full run had 1,592 passed and 1 failed, with 661 subtests passed; the failing summary workflow test used a made-up Claude model name, and after the fix it passed on its own. The installed-package check passed. Independent review found no critical issue.
- 2026-12-11: Fixed two [dashboard](tasks/06-dashboard.md) links. Unverified Markdown citations open the source document. Summary plans named `new` now open their approval page. Both focused tests passed.
- 2026-12-11: Updated the [dashboard](tasks/06-dashboard.md) after owner review. The overview shows run time per start or resume run. Group notes can be removed before the plan is frozen; the notes and the draft's grouping records move to a `discarded` folder, and nothing is deleted. Pages no longer show calls remaining. The affected app tests passed.
- 2026-12-11: Implemented the [dashboard](tasks/06-dashboard.md) as the `marketsrecon.app` subpackage, outside the engine's implementation hashes. It covers upload with a full validation report, group notes, plan, approval from the confirmed hash and limit, background start, stop and resume, per-unit progress, results with the evidence panel, failures, frozen page and document views, outputs, and summary runs with downloads. It uses FastAPI, Jinja2, plain CSS and a little JavaScript, with no CDN or external font. Independent review found no security or data-loss defect. It found that a reused pid could make a dead run look live, which is fixed with a per-run worker lock, and that comments cited outside documents, which now state the behavior. Four focused app tests pass. The full run passed 1,587 tests and 661 subtests, along with the installed-package check. A one-time render check of 23 page states found no errors. The product plan now says model access is per model family, and that V1 analysts record decisions in the exported spreadsheet.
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
The [dashboard](tasks/06-dashboard.md),
[model choice per step](tasks/07-model-choice.md) and
[simple dashboard](tasks/08-simple-dashboard.md) are complete with synthetic
acceptance. The private engine parity check was not run for the simple
dashboard, whose PDF-only rows newly drive the engine's PDF source path.
Next is an owner-approved live comparison through the dashboard, then packaging for
the agreed deployment (item 11 in the product plan's delivery order). Provider, deployment, and analyst workflow
decisions remain open in the [product plan](PRODUCT_PLAN.md).
