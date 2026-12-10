# Task 02 - Batch summaries and binder

Status: Complete. Implemented and independently reviewed. Synthetic acceptance
passed.

## Implementation prompt

Add a follow-on summary run to the batch service from Task 01. It produces
per-source digests, firm pages, and the Word binder from a completed batch's
verified results, without repeating extraction. The operator CLI and future
app worker create, authorize, start, inspect, and resume it through the same
service. Use the reviewed engine and preserve its prompts, model defaults, and
artifact contracts. Use synthetic inputs and fake runners for every test.

Start by reading [the product plan](../PRODUCT_PLAN.md),
[the results contract](../docs/RESULTS_CONTRACT.md), the Task 01 service
(`marketsrecon.batch` and its `batch_*` modules), and
`summarize.run_digests`, `summarize.load_run_sources`,
`summarize.run_firmpages`, and `summarize.bind_pages`.

## Summary plan

- Summaries always run as a separate summary plan bound to one completed
  batch. The batch plan and its accepted output sets stay unchanged, and
  existing batch plans keep loading and resuming.
- A summary plan can be created only when the batch job is completed or
  partially failed with its outputs ready. It records the batch plan hash, the
  verified reconciliation receipt, and the validated results `content_sha256`.
- The summary plan selects digests, digests and firm pages, or all three
  stages including the binder. A later stage requires every earlier stage.
- Freeze the effective digest and firm-page engine, model, and effort, resolved
  from the engine's existing defaults when omitted, plus the binder title and
  Markdown formatting option, the summary code, and the prompts. Plan and
  status run offline.
- The summary plan has its own owner authorization bound to its exact hash and
  its own cumulative model-call limit covering every attempt, repair, retry,
  and resume. Propose a generous default in the spirit of Task 01: enough for
  every included source's digest and every firm's page to run in full at least
  twice, with repairs. Show used and remaining calls in status.
- A summary run holds its own single-writer guard and also refuses to start or
  resume while the batch job is running. Batch processing likewise refuses to
  resume while a summary run for it is running.
- Several summary plans may exist for one batch. Each is independent and keeps
  its own receipts.

## Engine fit

Task 01 runs each companion group, or each ungrouped source, as its own
engine run and seals it. The digest stage was written for one run folder that
holds every source. Adapt to the per-run layout in the service, not by
changing the digest logic:

- Call `run_digests` once per included source, with its unit's verified run
  folder, the batch's authoritative `results.json`, and `only` set to that
  source. Verify the unit's checkpoint before each call.
- Summary stages never write inside a sealed unit or any other batch artifact.
  Pass an explicit recording context whose record directory lies in the
  summary run's own attempt area. The engine's default would write model
  records into the unit's work folder and break Task 01's checkpoint
  verification. Test that every sealed unit still verifies after a summary
  run.
- The engine finds a run's working files in the `work` folder beside the run
  folder. If that folder is missing, it falls back to the current working
  directory. Verify the expected folder exists before each call and fail
  explicitly instead of allowing the fallback.
- Separate digest calls must not overwrite each other's digests or provenance
  reports. Keep a provenance record for every source.
- Run `run_firmpages` over the complete verified digest set, then `bind_pages`.

## Processing and recovery

- Bind each stage's receipt to the summary plan, the batch plan hash, the
  results `content_sha256`, and its artifact hashes.
- The batch's reconciled result stays available for review while summaries
  are pending. Status shows pending and failed stages.
- Resume reuses verified digests and firm pages and restarts incomplete ones
  in a new attempt, preserving earlier attempts and receipts.
- Before each stage and immediately before building or reusing a binder,
  validate the batch's authoritative `results.json` with
  `results.load_results`. Verify the reconciliation receipt and the receipts
  for the full expected digest and firm-page sets against the summary plan,
  the validated `content_sha256`, and their artifact hashes. Pass `bind_pages`
  a directory containing exactly the verified firm pages as its Markdown
  inputs. Report a validation failure explicitly and withhold the binder.
- A changed authoritative results version makes the summary plan stale. Fail
  explicitly; a new summary plan is needed. Mark the summary run's outputs
  ready only after each selected stage has published verified artifacts.

## Acceptance

- Complete a synthetic batch through Task 01, then create, authorize, and run
  a summary plan with fixture responses. Verify zero extraction or
  reconciliation calls, the results version, per-source provenance, and source
  links in firm pages and the binder. Verify every sealed batch unit and the
  batch publication still verify afterwards.
- Verify each stage selection, that a summary plan is refused for a batch that
  is not complete, and that a summary run and batch processing cannot run at
  the same time.
- Interrupt a digest partway through. Confirm the reconciled result stays
  readable, status reports the pending stage, and the summary run's outputs
  stay unready. Resume and prove finished digests make no new calls.
- Remove a unit's work folder and confirm the digest stage fails explicitly
  without reading from the invocation directory.
- After firm pages publish, change the authoritative results and resume at
  binding. Test both an invalid edit that leaves the recorded content hash
  unchanged and a valid replacement with a different content version. Verify
  the service reports the failure, withholds the binder, and leaves outputs
  unready. Verify the same behavior if a receipted firm page changes or an
  expected firm page and its receipt are both missing. Verify any extra
  Markdown page is excluded from the binder's inputs.
- Confirm missing or mismatched authorization and an exhausted call limit stop
  summary dispatch, including after a resume. Change the defaults supplied to
  the plan builder after freeze and verify the run uses the recorded settings.
- Run the documented summary commands from outside the job directory.

```sh
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/unit
.venv/bin/python -B scripts/check_installed_package.py
```

Document the summary plan, authorization, start, status, and resume commands
in the README. Record commands, outcomes, and any open decisions here before
marking the task complete.

## Independent review prompt

Review the diff against this brief, Task 01's service contracts, and the
handoff rules in [AGENTS.md](../AGENTS.md). Trace summary plan creation,
authorization, interruption, resume, concurrent batch and summary runs,
results-version changes, and readiness. Confirm no summary stage writes into
sealed batch artifacts. Verify that tests use fake runners and that summary
prompts and defaults are unchanged. Report specific findings, then verify their
resolution before integration.

## Verification

Ran the acceptance commands from the repository root on 2026-12-11.

| Command | Outcome |
| --- | --- |
| `.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/unit` | 1,348 passed and 661 subtests passed, with zero failures or skips. |
| `.venv/bin/python -B scripts/check_installed_package.py` | Passed. Verified help for 8 CLI entry points, 396 taxonomy leaves, 17 asset constants, 61 provenance inputs, and the absence of deferred modules. |

The synthetic acceptance batch has six sources over three firms: two
separate sources from one firm with conflicting views on the same leaf, a
two-source companion group, a source without allocation calls, and a source
that fails explicitly. It completed through the batch service as partially
failed with outputs ready. Summary plans then digested the five included
sources and wrote three firm pages and the binder with injected fake runners.
The runs made zero extraction, reconciliation, or export calls. The batch
call ledger and every batch artifact outside the summary store stayed
unchanged (the snapshot excludes coordination lock files, which summary runs
open to exclude batch processing),
and every sealed unit and the batch publication still verified. Each digest,
firm-page sidecar, and stage receipt records the validated results
`content_sha256` frozen in the plan. Every included source keeps its own
digest provenance report. Each firm page lists the source links for its
firm's included sources, and the binder carries every included source link
and no link for the failed source.

The recovery checks covered each stage selection, refusal of a summary plan
for an incomplete batch, and mutual exclusion in both directions while a
real run was in progress. Runs interrupted in a digest, in a firm page, and
at binding resumed by reusing verified work, with no new calls for finished
items. A removed unit work folder failed the digest stage explicitly without
reading from the invocation directory. At binding, an invalid results edit
that kept the recorded content hash, a valid replacement with a new content
version, a changed firm page, and a missing firm page with its receipt each
withheld the binder and left outputs unready. Extra Markdown pages were
excluded from the binder's inputs. Missing or mismatched authorization and
an exhausted call limit stopped dispatch at start and after resume. After
the plan builder's defaults changed, start and resume used the recorded
settings. The documented `summary plan`, `summary start`, `summary status`,
and `summary resume` commands ran as written from outside the job directory.

Two independent reviews traced plan creation, authorization, interruption,
resume, concurrent runs, results-version changes, readiness, sealed-artifact
isolation, engine contracts, tests, and the handoff rules. Their fixes:

- A stop during or after sealing a receipt leaves the attempt running, so
  resume reuses the sealed item.
- An attempt's model calls are verified from its own model records folder
  only, so source and firm names starting with `attempt-` work.
- Summary errors name summary records and artifacts while batch messages are
  unchanged, and an unknown summary ID reports that no summary plan exists.
- Smaller fixes: status tolerates reservations made by a running writer, a
  digest call rechecks the unit work folder after the call, re-planning
  completes a plan creation stopped before its state was written, the busy
  refusal names what holds the batch, and the README wording matches.

Both reviewers verified the fixes before integration. A later pull request
review led to one more fix: when batch processing is refused, naming the
running summary runs uses the summary store's checked paths. A linked
summaries folder is not listed, and a linked or unreadable summary entry is
skipped without opening or creating anything outside the job directory, so
the refusal stays a busy refusal.

## Open decisions

- The private engine parity check described in the product plan was not run
  for this task. Engine stage code, prompts, and model defaults are
  unchanged. The maintainer decides whether to run it.
- Live summary runs need their own owner authorization and were not
  exercised.
- Summary outputs stay in the summary store and status lists their paths.
  The app worker still needs to decide how outputs are delivered.
- Frozen code hashes cover all package code. An unfinished summary plan made
  before a code upgrade must be finished first or planned again.
- After the authoritative results change, a new summary plan needs a batch
  whose results verify against its publication again. This ties into the
  later analyst-overlay results versions.
