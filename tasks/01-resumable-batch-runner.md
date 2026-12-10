# Task 01 - Shared resumable batch runner

Status: Ready for offline implementation.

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
throughout this task. A future live batch has its own plan and owner
authorization.

## Inputs and interfaces

- Accept the existing source CSV shape for local Markdown with optional paired
  PDFs. Resolve relative paths without changing the process working directory.
  Document the path rule and test invocation from another directory. A row
  needs a local input for this workflow. Preserve any URL as citation metadata.
  Validate identities, duplicate entries, missing inputs, and private output
  paths before dispatch.
- Provide plan, start, status, and resume operations through the Python service
  and a thin CLI. Document their exact commands. Keep the parent job and
  attempt records durable so a future worker can query state after restart.
- Freeze the ordered source manifest, relevant document and companion input
  bytes, effective stage and model settings, selected outputs, code, prompts,
  and taxonomy. Associate the run with this plan and its hash. Plan and
  status run offline. Pass authorization and budgets through the job service.
  Before a real dispatch or resume, require authorization for the exact plan
  and enforce its cumulative attempt and spend limits. Use injected fake
  runners for this implementation's acceptance.
- The first acceptance fixture uses independent documents. If the engine is
  given companions with shared processing context, preserve their dependence
  when choosing the checkpoint unit. Surface an explicit input error for
  unsupported combinations.

## Processing and recovery

1. Reuse `ingest.load_sources` and `run.run_pipeline`. Invoke the engine with
   an injected runner, private work area, and explicit recording context.
   Preserve captured inputs, model attempt records, `output.csv`,
   `source_records.json`, failure rows, and provenance. A valid source with
   zero calls still needs a checkpoint.
2. Publish a source checkpoint only after validating its artifact set. Bind
   it to the plan, source identity, content and configuration hashes. Resume
   unchanged completed work with verified artifacts. Restart an interrupted
   source at its beginning in a new attempt. Preserve the earlier attempt
   for audit. A changed input or corrupt receipt must surface explicitly
   before any reuse or dispatch.
3. Keep job state and a single-writer guard independent of model transport
   output. Track queued, running, interrupted, failed, partially failed, and
   completed work. Track review status and output readiness separately.
   Account for every source, including failures, before reconciling. Preserve
   cumulative reservations on resume and store missing usage as unknown.
4. Use `reconcile.run_reconcile` and `reconcile.write_outputs` to reconcile all
   included source outputs in manifest order with their typed sidecars and
   publish a validated
   `<batch>/reconciled/results.json`. Call `export.export` on that file. Keep
   reconciliation audit evidence, including cross-source conflicts and failures.
   Seal each successful stage with a receipt bound to the plan and artifact
   hashes. A publication retry must recover safely while reusing verified
   source and stage outputs.
5. When selected, run `summarize.run_digests` from captured source runs, then
   `run_firmpages` and `bind_pages`. Keep those outputs tied to the
   authoritative results version. Confirm the requested output stages in
   the plan. A valid reconciled result can become available for review while
   selected summaries are pending. Show failed or pending stages in status,
   preserve earlier receipts on resume, and mark all requested outputs ready
   only after each selected stage has published verified artifacts.

Task 01 ends with the operator CLI and callable service. The production model
adapter, HTTP API, dashboard, deployment, and analyst overlay are later work.
The batch-specific historical launchers remain private references.

## Acceptance

Add focused synthetic tests through the service and operator CLI.

- Complete a 105-source run with an injected runner. Include a valid source
  with zero calls, an explicit source failure, and matching or conflicting calls
  for one firm and leaf across separate sources. Verify complete accounting,
  deterministic order, typed sidecars, authoritative results, and export twins.
- Interrupt partway through a source and at a downstream publication boundary.
  Resume and prove successful unchanged sources make no new calls. Confirm
  incomplete work gets a new attempt and finalized results stay loadable.
- Exercise two starts or resumes for the same job and verify one writer owns
  it. Check that tampered plans, changed source bytes, settings, or artifacts
  fail visibly and that incomplete outputs cannot appear ready.
- Use a fake dispatcher to verify that missing authorization and exhausted
  cumulative launch limits stop a dispatch, including after a resume.
- Exercise selected summaries and binding with fixture responses. Verify the
  results version and source links. Interrupt a selected summary and confirm
  that the reconciled result remains readable while the job reports the
  pending stage and leaves the complete deliverable status unset.
- Compare the final outputs with the same synthetic inputs processed through
  the existing engine stages. Preserve the model-free exact-leaf rule and
  all stage defaults.

```sh
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/unit
.venv/bin/python -B scripts/check_installed_package.py
```

Run the maintainer qv3 steps in [the product plan](../PRODUCT_PLAN.md#maintainer-verification).
Keep missing or altered references visible. Record commands, outcomes, and
any open decisions here before marking the task complete.

## Independent review prompt

Review the diff against this brief and the documented engine contracts.
Trace the CLI and service through interruption, duplicate start, source
failure, stale input, and final publication. Check that each accepted
checkpoint proves what it reuses and that exports read the authoritative
file. Verify that tests use fake runners and that current engine defaults
and private boundaries are preserved. Report specific findings on the
changed code, then verify their resolution before integration.
