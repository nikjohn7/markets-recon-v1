# Task 01 - Shared resumable batch runner

Status: Complete. Implemented and independently reviewed. Synthetic acceptance
and the private engine parity check passed.

## Implementation prompt

Implement one persistent batch service and an operator CLI that invokes it.
The CLI must take a source manifest through extraction, whole-batch
reconciliation, and export. It must show progress and resume an interrupted
job from verified source checkpoints. Expose the same service functions for
the future app worker. Use the reviewed engine and preserve its decisions,
prompts, model defaults, and artifact contracts.

Start by reading [the product plan](../PRODUCT_PLAN.md),
[the results contract](../docs/RESULTS_CONTRACT.md), and the relevant engine
entry points. Work on a task branch. Use synthetic inputs and fake runners
for every test in this task. A live batch needs its own plan and owner
authorization.

Summaries and the binder are [Task 02](02-batch-summaries.md). Leave a clear
place for later output stages in the plan, receipts, and status, but do not
implement them here.

## Inputs and interfaces

- Accept the existing source CSV shape for local Markdown with optional paired
  PDFs. A relative `local_file` or `pdf_file` resolves against the directory
  that contains the source CSV, not the invocation directory. Resolve every
  input to an absolute path when the plan is frozen. Do not change the process
  working directory. Document this rule and test invocation from another
  directory. A row needs a local input for this workflow. Preserve any URL as
  citation metadata. Validate identities, duplicate entries, missing inputs,
  and private output paths before dispatch.
- Provide plan, start, status, resume, and group resolution operations through
  the Python service and a thin CLI. Document their exact commands. Keep the
  parent job and attempt records durable so a future worker can query state
  after restart.
- Freeze the ordered source manifest, relevant document and companion input
  bytes, effective stage and model settings, selected outputs, code, prompts,
  and taxonomy. Resolve omitted settings from the existing engine defaults at
  plan freeze and record the effective values for each selected stage. Associate
  the run with this plan and its hash. Plan and status run offline.
- Support companion groups, whose documents are read together. An optional
  `group` column in the source CSV is the documented way to declare them:
  rows with the same label form one group, and a blank label means the source
  stands alone. Operators may instead supply free-text group notes. Rows in a
  group keep their manifest order, which sets the order the engine reads them.
- Resolve group notes in a separate service and CLI operation before freezing
  the batch plan. Preview an offline grouping request that hashes the ordered
  manifest, resolver source fields, notes bytes, resolver code and prompt,
  effective engine, model and effort, and a one-call limit. Resolve omitted
  settings from the engine's existing resolver defaults. Require separate
  owner authorization recorded for the job and bound to the exact request
  hash. Verify the frozen request and reserve its call under the job's
  single-writer guard. Invoke the existing resolver in a batch mode with
  repairs disabled to enforce the one-attempt limit. Preserve the attempt,
  outcome, resolved groups and warnings in a private receipt bound to the
  request hash. Reuse a successful receipt after verifying it against the
  request and recorded attempt.
- For jobs with notes, the offline plan preview requires a verified matching
  receipt. Show the groups and warnings and bind them and the receipt hash to
  the final plan. Extraction and resume use the frozen groups. Fail explicitly
  for a missing, failed or stale resolution, an unmatched note, or a dropped
  source. If the `group` column and notes are both supplied, their group
  memberships must agree.

## Authorization and limits

- Before starting or resuming batch processing, require owner authorization
  recorded for the job and bound to the exact final plan hash. Pass it through
  the job service. A missing or mismatched authorization stops batch processing
  before any model call.
- The authorization sets a cumulative model-call limit that covers every
  attempt, including prior grouping dispatches for the job, failed attempts,
  repairs, retries, and resumes. Record each call reservation before dispatch.
  On start and resume, include the recorded grouping count in the calls used
  and stop before the next dispatch if the limit is exhausted. The plan
  proposes a generous default that covers grouping and enough calls for every
  source to run in full at least twice, with the engine's normal repairs and
  retries. The owner can raise it. Show used and remaining calls in status.
- There is no spend limit in this task. Record any reported usage and cost
  with each attempt and store missing usage as unknown.
- Live dispatch uses the existing engine runner. Start and resume pass the
  frozen settings explicitly. If those settings or the frozen inputs, code,
  prompts or taxonomy cannot be verified and used, fail before dispatch.
  Tests inject a fake runner through the same service path. Live dispatch is
  outside this task's acceptance.

## Processing and recovery

1. The checkpoint unit is one companion group; a source outside any group is
   a group of one. Run each unit through `ingest.load_sources` and
   `run.run_pipeline` as its own engine run, with its own run ID and output
   root inside the job's private work area, an injected runner, and explicit
   recording context. The engine groups calls by group (or source) and leaf
   during assembly, so per-unit runs match one whole-batch run. Add a minimal
   structural option to `run_pipeline` to accept an already-resolved grouping
   instead of notes, with no change to prompts or reading logic. Preserve captured inputs, model attempt records,
   `output.csv`, `source_records.json`, failure rows, and provenance. A valid
   source with zero calls still needs a checkpoint.
2. Publish a source checkpoint only after validating its artifact set. Bind
   it to the plan, source identity, content and configuration hashes. Resume
   unchanged completed work with verified artifacts. Restart an interrupted
   unit at the beginning of its first source in a new attempt. Preserve the earlier attempt
   for audit. A changed input or corrupt receipt must surface explicitly
   before any reuse or dispatch.
3. Keep job state and a single-writer guard independent of model transport
   output. Track queued, running, interrupted, failed, partially failed, and
   completed work. Track review status and output readiness separately.
   Account for every source, including failures, before reconciling. Preserve
   the cumulative call count on resume.
4. Use `reconcile.run_reconcile` and `reconcile.write_outputs` to reconcile all
   included source outputs in manifest order with their typed sidecars and
   publish a validated `<batch>/reconciled/results.json`. Call `export.export`
   on that file. Keep reconciliation audit evidence, including cross-source
   conflicts and failures. Seal each successful stage with a receipt bound to
   the plan and artifact hashes. A publication retry must recover safely while
   reusing verified source and stage outputs. Mark the job's outputs ready only
   after every selected stage has published verified artifacts.

Task 01 ends with the operator CLI and callable service. Summaries, the
production model adapter, HTTP API, dashboard, deployment, and analyst
overlay are later work.

## Acceptance

Add focused synthetic tests through the service and operator CLI.

- Complete a 105-source run with an injected runner. Include a valid source
  with zero calls, an explicit source failure, and matching or conflicting calls
  for one firm and leaf across separate sources, and one companion group. Verify complete accounting,
  deterministic order, typed sidecars, authoritative results, and export twins.
- Interrupt partway through a source and at a downstream publication boundary.
  Resume and prove successful unchanged sources make no new calls. Confirm
  incomplete work gets a new attempt and finalized results stay loadable.
- Exercise two starts or resumes for the same job and verify one writer owns
  it. Check that tampered plans, changed source bytes, settings, or artifacts
  fail visibly and that incomplete outputs cannot appear ready.
- Use a fake dispatcher to verify that missing or mismatched authorization and
  an exhausted cumulative call limit stop a dispatch, including after a resume.
  Verify the grouping dispatch reduces the allowance at start and resume.
- Change the defaults supplied to the plan builder after freeze and verify
  start and resume use the recorded settings. Verify a recorded setting that
  cannot be honored stops dispatch.
- Run a batch with companion groups declared by the `group` column, and
  another declared by notes resolved through a fake runner. Verify plan and
  status make zero calls and grouping makes one recorded call only with
  matching authorization. Repeating a successful grouping request reuses
  the verified receipt with zero new calls. Verify the frozen grouping is
  shown in the plan and reused on resume with zero resolver calls. Confirm
  an interruption inside a group restarts only that group. Verify a malformed
  response uses one attempt and fails explicitly. Verify a partial or stale
  resolution and a column that disagrees with the notes also fail explicitly.
- Resolve relative inputs against the source CSV when invoked from another
  directory, with Markdown and PDF files in separate folders.
- Process the same synthetic inputs through the existing engine stages in one
  whole-batch run and compare the results. Run IDs, timestamps, paths, and
  hashes will differ. The results must match on firm, leaf, view, confidence,
  review status, evidence passages, and failure rows. Preserve the model-free
  exact-leaf rule and all stage defaults.

```sh
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/unit
.venv/bin/python -B scripts/check_installed_package.py
```

Run the private engine parity check described in
[the product plan](../PRODUCT_PLAN.md#maintainer-verification). Record only its
command name, date, and pass and fail counts here. Keep details and open
decisions from the private check in private maintainer notes. Record the
synthetic acceptance commands, outcomes, and open implementation decisions
here before marking the task complete.

## Independent review prompt

Review the diff against this brief, the documented engine contracts, and the
handoff rules in [AGENTS.md](../AGENTS.md). Trace the CLI and service through
interruption, duplicate start, source failure, stale input, grouping, authorization,
and final publication. Check that each accepted checkpoint proves what it
reuses and that exports read the authoritative file. Verify that tests use
fake runners and that current engine defaults and private boundaries are
preserved. Report specific findings on the changed code, then verify their
resolution before integration.

## Verification

Ran the acceptance commands from the repository root on 2026-12-10.

| Command | Outcome |
| --- | --- |
| `.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/unit` | 1,210 passed and 661 subtests passed, with zero failures or skips. |
| `.venv/bin/python -B scripts/check_installed_package.py` | Passed. Verified help for 8 CLI entry points, 396 taxonomy leaves, 17 asset constants, 55 provenance inputs, and the absence of deferred modules. |

The 105-source synthetic run sealed 102 processing units, accounted for 104
completed sources and one explicit ingest failure, and recorded 207 injected
model dispatches. The validated result contained 95 authoritative rows and
9 ordered failures. The standalone whole-batch run matched the batch output
on firm, leaf, view, confidence, review status, evidence passages, ordered
failure rows, and stage defaults. The audited CSVs and both client CSV/XLSX
pairs matched. A separate five-source case with interleaved companion members
matched the authoritative content hash. A source with zero validated calls
was included in the 105-source run. A separate zero-chunk case verified that a
valid source could seal a checkpoint with zero model dispatches.

The documented `group preview`, `group resolve`, `plan`, `start`, `status`,
and `resume` commands were also verified from outside the source CSV's
directory using synthetic inputs and an injected runner. The recovery checks
verified single-writer access, reuse of sealed units, restart of interrupted
units, resumption at publication boundaries, and cumulative limits across
grouping and batch attempts.

Independent review verified seven fixes in the integrated change. Group
resolution rejects omitted or invented note lines and can finish interrupted
receipt publication from a matching saved outcome under the exact approval.
The job service secures empty owner-controlled directories and rejects unsafe
nonempty directories. Unit sealing and reuse require verified captured inputs,
model attempts and indexes, and typed lineage. Model records have their own
attempt directory, leaving the source snapshot namespace available for all
valid source IDs. Reconciliation restores whole-batch failure order and
orders interleaved companion decisions by their eligible calls and stage.

Pull request review added one fix. An interrupt that arrives after a model
call is reserved, including while the provider output is parsed, now records
the attempt as interrupted with its captured output and completes the
reservation once.

The private engine parity check described in the product plan ran against
this change on 2026-12-10 as `python -m pytest -q` over the private parity
suite, with this package's `src` on `PYTHONPATH`: 24 passed, 0 failed.

Synthetic parity covers equivalent per-decision model responses and the tested
input failures. The standalone engine can send shared-evidence judgments for
several sources in a single provider request. A failure of that request can
affect every included source. The batch service confines each such request to
its processing unit.
