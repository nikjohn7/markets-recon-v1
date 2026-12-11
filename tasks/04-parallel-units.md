# Task 04 - Parallel processing units

Status: Complete. Implemented and independently reviewed. Synthetic acceptance passed.

## Goal

Let one batch job process several units at once, so a batch of about 100
documents finishes in a reasonable time. A unit is a standalone source or a
companion group, as in [Task 01](01-resumable-batch-runner.md). Results must
be identical to processing one unit at a time. The summary run from
[Task 02](02-batch-summaries.md) uses the same option for its per-source
digests and per-firm pages. Change no prompt, model, threshold, or
interpretation.

## What was built

- `start` and `resume` take `--workers N`, and summary `start` and `resume`
  take the same option. The matching service parameter is `workers`. The
  default is 3. The value is an execution setting outside the plan hash. Each
  unit, digest, and firm page attempt records it, and batch and summary
  status show the latest value as `workers`.
- `marketsrecon.batch_workers` runs items under the one process that holds
  the job's writer lock. That process begins each attempt, captures its
  inputs, reserves and finishes every model call, verifies the outputs, and
  seals the receipt. With one worker, the engine work runs in that process
  exactly as before. With more, up to N items run at once, each in a separate
  spawned worker process, because the engine keeps per-run state that is not
  safe to share between threads. A worker writes only inside its attempt
  directory.
- Before each model call, a worker asks the coordinator to reserve the call.
  After the call is recorded, it asks the coordinator to finish the
  reservation. The coordinator checks and charges the cumulative call limit
  one request at a time, so no call starts once the limit is exhausted. Batch
  and summary dispatch now select an attempt's calls by attempt, because
  concurrent attempts interleave in the call ledger.
- Reconciliation, export, and the binder still run once, after every item
  finishes. Units are read in manifest order and digests and pages in plan
  order, so results do not depend on N or on completion order.
- When an item fails, no new item starts. Items already running finish and
  seal, and then the first failure is raised. Ctrl-C, or an interrupt raised
  in any worker, stops every worker. Each worker runs in its own process
  group, so the coordinator interrupts it once. The worker records its
  interrupted model call and exits within a grace period, after which it is
  killed. Each worker reports the process group of every model CLI it
  starts and stops, through the transport's process-group observer, in slots
  the coordinator reads. When a worker exits, including when it is killed at
  the end of the grace period, the coordinator kills every CLI process group
  the worker still reports, so no call continues outside the job's call
  accounting. Its attempt is marked interrupted. A worker whose coordinator exits
  interrupts its own model call, which stops the model CLI, and exits. Resume
  reuses sealed units and restarts interrupted ones in new attempts, as
  before.
- The proposed call limit allows 20 calls for each Markdown text chunk that
  the engine's chunker makes under the plan's frozen text layout, plus 20 for
  each source with a paired PDF, plus grouping calls and the reconciliation
  allowance. A size-based estimate proposed thousands of calls for single
  documents that used a handful. The paired PDF's pages are chosen by an
  inventory scan at ingest, so the plan allows one page chunk per paired PDF
  and stays offline. Text that cannot be read counts as one chunk, because
  ingest fails it before any model call.
- Tests that inspect a fake runner's recorded calls, use threads, or patch
  modules pass `workers=1` or `--workers 1`, so they keep covering the
  one-at-a-time path. Worker processes need a picklable runner.

## Tests

`tests/unit/test_batch_workers.py` uses small synthetic batches and picklable
fake runners. The runners coordinate through marker files, so a call can wait
until a set number of calls are in flight at once.

1. A six-source batch with a conflict pair, a companion group, a note
   with no allocation view, and an ingest failure publishes the same authoritative
   content hash, rows, documents, and client CSVs with one worker and with
   three. With three workers, three units' first calls are in flight together.
2. Three workers request their first calls together under a two-call limit.
   Exactly two calls are reserved and run, the job fails with the limit
   error, and no unit seals.
3. One unit seals while two others are in flight, and a fourth unit's worker
   is interrupted. The job stops, the in-flight calls are recorded as
   interrupted, and resume reuses the sealed unit with no new call and
   restarts the other three in new attempts.
4. Three digests run at once, followed by firm pages. The digest and firm page
   outputs are byte-identical to a summary run with one worker.
5. A worker starts a long-running fake model CLI and ignores the stop
   interrupt. The coordinator kills the worker at the end of the grace period
   and then kills the CLI's process group.

`tests/unit/test_batch_foundation.py` checks that a source whose Markdown makes
two whole-document chunks, with a paired PDF, proposes 20 x (2 + 1) calls
plus its grouping and reconciliation calls.

The documented summary commands run as written, so their test now uses the
default of three workers. It checks the call ledger rather than the fake
runner's in-memory call list.

## Verification

Ran from the repository root on 2026-12-11.

| Command | Outcome |
| --- | --- |
| `.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/unit` | 1,501 passed and 661 subtests passed; 8 failed and 43 errors, all from plans built over deliberately unreadable synthetic text. |
| `.venv/bin/python -B -m pytest -q -p no:cacheprovider` over the 18 batch, summary, transport, and worker test files | 334 passed after the fix below. |
| `.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/unit`, final run on the committed change | 1,552 passed and 661 subtests passed, with zero failures. |
| `.venv/bin/python -B scripts/check_installed_package.py` | Passed. Verified help for 8 CLI entry points, 396 taxonomy leaves, 17 asset constants, 64 provenance inputs, and the absence of deferred modules. |

The first full run's failures came from the new chunk count, which
raised a plan error for synthetic sources whose text is deliberately not
UTF-8 so that ingest fails them. Such text now counts as one chunk. The
re-run covered every test file that builds a batch or summary plan or runs
workers, including `tests/unit/test_batch_workflow.py`,
`tests/unit/test_summary_cli.py`, `tests/unit/test_summary_digests.py`,
`tests/unit/test_summary_pages.py`, `tests/unit/test_batch_workers.py`, and
`tests/unit/test_batch_foundation.py`. A final full run on the committed change passed cleanly.

The new worker test fails when the coordinator does not kill the reported
CLI process groups and passes with it.

Independent review found no blocking defect and led to three fixes in the
coordinator. A stop now kills workers still running at the end of the grace
period, which also ends a read left blocked by an interrupted message. A
failed seal is recorded as that item's failure while other running items
finish, matching one-worker runs, which leave the attempt for recovery. An
interrupt between starting a worker and registering it now discards that
worker.
