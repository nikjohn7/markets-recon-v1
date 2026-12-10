# Task 02 - Batch summaries and binder

Status: Blocked on [Task 01](01-resumable-batch-runner.md).

## Implementation prompt

Add the selectable summary stages to the batch service from Task 01: per-source
digests, firm pages, and the Word binder. The operator CLI and future app
worker select them in the plan and run them through the same service. Use the
reviewed engine and preserve its prompts, model defaults, and artifact
contracts. Use synthetic inputs and fake runners for every test.

Start by reading [the product plan](../PRODUCT_PLAN.md),
[the results contract](../docs/RESULTS_CONTRACT.md), the Task 01 service, and
`summarize.run_digests`, `summarize.load_run_sources`,
`summarize.run_firmpages`, and `summarize.bind_pages`.

## Engine fit

Task 01 runs each companion group, or each ungrouped source, as its own
engine run. The digest stage was written for one run folder that holds every
source. Adapt to the per-run layout in the service, not by changing the
digest logic:

- Call `run_digests` once per included source, with its group's run folder,
  the batch's authoritative `results.json`, and `only` set to that source.
- The engine finds a run's working files in the `work` folder beside the run
  folder. If that folder is missing, it falls back to the current working
  directory. The service must verify the expected folder exists before each
  call and fail explicitly instead of allowing the fallback.
- Separate digest calls must not overwrite each other's digests or provenance
  reports. Keep a provenance record for every source.
- Run `run_firmpages` over the complete digest set, then `bind_pages`.

## Processing and recovery

- Confirm the requested output stages in the plan. Bind each stage's receipt
  to the plan, the authoritative results version, and its artifact hashes.
- A valid reconciled result is available for review while selected summaries
  are pending. Status shows pending and failed stages.
- Resume reuses verified digests and restarts incomplete ones in a new
  attempt, preserving earlier attempts and receipts. Summary model calls count
  against the job's cumulative call limit and need the plan's authorization.
- A changed results file invalidates downstream summaries. Mark all requested
  outputs ready only after each selected stage has published verified
  artifacts.

## Acceptance

- Run selected summaries and binding with fixture responses over a
  multi-source synthetic batch. Verify the results version, per-source
  provenance, and source links in firm pages and the binder.
- Interrupt a digest partway through. Confirm the reconciled result stays
  readable, status reports the pending stage, and the complete deliverable
  status stays unset. Resume and prove finished digests make no new calls.
- Remove a source's work folder and confirm the digest stage fails explicitly
  without reading from the invocation directory.
- Confirm an exhausted call limit or missing authorization stops summary
  dispatch.

```sh
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/unit
.venv/bin/python -B scripts/check_installed_package.py
```

Record commands, outcomes, and any open decisions here before marking the
task complete.

## Independent review prompt

Review the diff against this brief, Task 01's service contracts, and the
handoff rules in [AGENTS.md](../AGENTS.md). Trace selection, interruption,
resume, results-version changes, and readiness. Verify that tests use fake
runners and that summary prompts and defaults are unchanged. Report specific
findings, then verify their resolution before integration.
