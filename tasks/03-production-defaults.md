# Task 03 - Production defaults and model transport

Status: In progress.

## Implementation prompt

Make the batch service run the reviewed production profile as its default.
A new plan with no overrides must freeze the production models, text layout,
qualifier extraction, batch reconciliation, and summary settings below, and
dispatch through a model transport that reads PDF pages the way the profile
requires. Change no prompt text and no interpretation logic.

This brief is the reviewed settings task that
[AGENTS.md](../AGENTS.md#product-contracts) requires for model,
prompt-selection, and threshold changes. Keep those changes separate from
structural work: the transport and reconciliation wiring here exist only to
run the profile faithfully. Defaults not named below stay as they are.

Start by reading [the product plan](../PRODUCT_PLAN.md),
[the results contract](../docs/RESULTS_CONTRACT.md), the batch service from
[Task 01](01-resumable-batch-runner.md) and the summary run from
[Task 02](02-batch-summaries.md), the engine's runner interface and default
settings, `reconcile.run_reconcile`, and `summarize.format_markdown`. Work on
a task branch. Use synthetic inputs and fake runners for every test. A live
batch needs its own plan and owner authorization.

## Defaults

A new plan with no overrides freezes these effective settings.

| Stage | Engine | Model | Effort | Notes |
| --- | --- | --- | --- | --- |
| Analyze | codex | `gpt-6.2-sol` | high | |
| Checker | claude | `claude-opus-5-5` | high | Checker context off |
| Arbiter | claude | `claude-sonnet-5-5` | high | |
| Quote visual check | claude | `claude-haiku-5-5` | high | |
| Shared-evidence gate | codex | `gpt-6.1-terra` | high | Gate on |
| Batch reconciliation | codex | `gpt-6.2-sol` | medium | Near-leaf step only |
| Summary digests | claude | `claude-sonnet-5-5` | medium | |
| Summary firm pages | claude | `claude-sonnet-5-5` | high | |

- Add `gpt-6.1-terra` to the Codex model allowlist.
- Text layout defaults to `whole_document`, with a 30,000-character target and
  a 40,000-character maximum.
- Explicit overrides keep working and are frozen as given. Plan output shows
  every effective value.

## Model transport

Implement the transport behind V1's existing runner interface so tests inject
fakes, attempt recording stays complete, and a later direct API mode can
reuse the page rendering.

- A Claude call that reads PDF pages receives a scoped PDF containing only the
  requested pages.
- A Codex call that reads pages receives pre-rendered page images at a fixed
  reference resolution.
- Every CLI call runs from an empty private working folder, with the reviewed
  flags and output-token limits, and receives its prompt on stdin.
- A rate-limited call is retried once after the reported delay. Record both
  attempts. Both count toward the job's call limit.
- Keep job state, usage, and recovery above the transport. Record unknown
  usage as unknown.

## Qualifier extraction

- Extraction uses the qualifier prompt variant with its qualifier visual
  check, with a page budget of 5.
- The qualifier visual check receives the full original PDF, not a
  single-page projection.
- Rename the qualifier prompt file and its selector values to neutral names
  and update the asset hashes. The prompt's bytes stay identical. Verify the
  byte equality in a test.

## Batch reconciliation

- The batch service calls `reconcile.run_reconcile` with the model on,
  `near_leaf=True`, and qualifier mode, using the reconciliation settings in
  the defaults table. Only the near-leaf step calls the model. The exact-leaf
  rule stays model-free.
- Freeze these settings in the plan. Reconciliation calls use the plan's
  authorization, reserve calls under the job's single-writer guard, and count
  toward the call limit. Raise the proposed default limit to cover them.
- Record reconciliation attempts in the job's attempt area. A resume after an
  interruption restarts reconciliation safely, reusing verified receipts and
  keeping every earlier attempt.

## Summaries and binder

- Summaries keep the models in the defaults table.
- The binder defaults to Markdown formatting with nested bullets and
  subheadings. Confirm that `summarize.format_markdown` output matches the
  reviewed rendering and cover it with a synthetic test.

## Existing plans

Decide and document how plans frozen before this change behave: either keep
their recorded settings or fail explicitly with a clear message. Record the
decision under Verification.

## Acceptance

Add focused synthetic tests through the service and operator CLI.

- Build a new plan with no overrides and verify it freezes exactly the
  settings in this brief, including reconciliation and summary settings.
- With fake runners, verify the transport sends scoped PDFs to Claude page
  reads and reference-resolution images to Codex page reads, runs each CLI
  from an empty private working folder with the reviewed flags, limits, and
  stdin prompt, and retries a rate-limited call once with both attempts
  recorded.
- Verify the qualifier visual check receives the full original PDF and the
  renamed qualifier prompt is byte-identical to the reviewed prompt.
- Verify reconciliation model calls stop without matching authorization,
  count toward and respect the call limit, are recorded in the attempt area,
  and restart safely on resume.
- Verify the binder's default Markdown formatting.
- Verify the documented behavior for plans frozen before this change.
- Rerun the [Task 01](01-resumable-batch-runner.md) synthetic
  batch-versus-standalone comparison with the new defaults and confirm it
  passes.
- Complete the production profile parity table below so each behavior maps
  to its V1 setting or code.
- Update the [README](../README.md) to state the default configuration.

```sh
.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/unit
.venv/bin/python -B scripts/check_installed_package.py
```

Tests use synthetic inputs and fake runners only. Make no live model calls.
The private engine parity check described in
[the product plan](../PRODUCT_PLAN.md#maintainer-verification) is recorded as
pending for the owner. Record only its command name, date, and pass and fail
counts here once it runs. Run the pre-commit scan from
[AGENTS.md](../AGENTS.md) and resolve every genuine hit.

## Independent review prompt

Review the diff against this brief, the documented engine contracts, and the
handoff rules in [AGENTS.md](../AGENTS.md). Confirm a new plan freezes the
production profile and that no prompt text or interpretation logic changed.
Trace a page-reading call through the transport for each engine, a
rate-limited retry, and reconciliation through authorization, call limit,
interruption, and resume. Check the parity table against the code and the
handling of plans frozen before this change. Verify that tests use fake
runners. Report specific findings on the changed code, then verify their
resolution before integration.

## Production profile parity

| Behavior | Production profile | V1 setting or code |
| --- | --- | --- |
| _To be completed during implementation_ | | |

## Verification

Pending.
