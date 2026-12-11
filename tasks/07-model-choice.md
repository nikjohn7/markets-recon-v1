# Task 07 - Model choice per step

Status: Complete. Implemented and independently reviewed. Synthetic acceptance passed.

## Goal

Let the operator choose, per step, which model family and model a batch or
summary run uses, while the production profile stays the default. A model of
the wrong family, for example Opus on a GPT step, cannot be chosen in the
dashboard and is rejected by the service. A client with only one provider,
for example only a Codex subscription, can run every step on that family.
Change no prompt, threshold or interpretation, and no production default.

## What was built

- **Model lists.** `llm.CLAUDE_MODELS` lists the Claude models
  (`claude-opus-5-5`, `claude-sonnet-5-5`, `claude-haiku-5-5`), used by
  subscription or API. GPT by subscription uses the Codex CLI models in
  `llm.CODEX_MODELS`. GPT by API takes any provider model ID, because
  OpenAI-compatible providers name models differently.
  `model_access.family_models(family, mode)` says which models are valid,
  and `model_access.check_model` explains a refusal in one sentence.
- **Plan checks.** Each step's frozen settings already hold its engine,
  model and effort, and API model IDs are already frozen per stage.
  `batch_plan.check_stage_models` checks every step against its family and
  that family's access mode. Batch plans, summary plans and group resolution
  requests run it when frozen and on every later command, so the terminal
  command and the dashboard get the same checks. A Claude model on a GPT
  step, or the reverse, fails before approval. Only a family that at least
  one step uses needs access. A plan records an unused family as
  `subscription`, so its key is never asked for.
- **Dashboard, new batch.** A Models section offers **Production profile**
  (shown read-only) or **Custom**. Custom shows one row per step: extraction,
  checker, arbiter, visual check, shared evidence and near-leaf
  reconciliation, plus group resolution when group notes are used. Each row
  has Family, Model and Effort. The Model list holds only the family's models
  for its access mode, or a text box for GPT by API. **All Claude** and
  **All GPT** set every row. A changed family resets the step's model to its
  production model or the family default, so a model never carries over to
  the other family. Access choices show only for families in use. A custom
  choice shows "Differs from the production profile; results may differ from
  earlier batches." Group resolution runs through the subscription CLI of its
  family. A changed group resolution model previews the notes again, so they
  are approved again.
- **Dashboard, new summary.** The same choice for source digests and firm
  pages, with an Update models button that builds nothing. Summary pages show
  access for the families the plan uses.
- **Plan and approval screens.** They list each step's frozen model,
  including group resolution, and say whether the plan differs from the
  production profile.
- **Fail fast.** A provider that rejects the key, account, payment or model
  raises `transport_inputs.AccessStop` (`api_transport.ApiStop` derives from
  it), as does a subscription CLI that is not installed. The batch and
  summary services then stop the whole job at once. With one worker no
  further call starts. With several, the coordinator interrupts the other
  workers, refuses new reservations and lets only the calls already in flight
  finish recording. The affected attempts and the job are `interrupted` with
  `Model access refused: <provider message>`, and no document is marked
  failed. The dashboard shows the message on the Interrupted batch or
  summary. Resume redoes the interrupted work once access is fixed.
- **Defaults.** A plan with no choices freezes exactly the production profile
  and records no model access settings, as before.

The terminal `plan` command keeps its options. It gets the new checks, so a
Claude `--api-model` must name a Claude model.

## Tests

| Test | Checks |
| --- | --- |
| `tests/unit/test_model_choice.py::test_default_plan_is_unchanged` | The default plan freezes the production stage settings and no model access, the same as an explicit production plan |
| `tests/unit/test_app_model_choice.py::test_mismatched_models_are_rejected_and_dropdowns_list_only_their_family` | A Claude model on a GPT step, a GPT model on a Claude step, and a Claude name as a GPT API model ID are rejected at planning; the dashboard lists only the row's family's models |
| `tests/unit/test_model_choice.py::test_all_gpt_plan_runs_with_only_gpt_access` | An all-GPT plan with only the GPT key set plans with Claude recorded as subscription, is approved, and runs with a fake runner using only GPT calls |
| `tests/unit/test_model_choice.py::test_provider_rejection_stops_the_job_at_once` | With one and two workers, a provider rejection on the first call stops the job as interrupted with the message, marks no document failed, uses at most the calls in flight, and resume then completes the job |

Three existing tests used made-up Claude model names, which plans now
refuse. Two model access tests now use `claude-opus-5-5` as the API model
ID, which still differs from the stage's frozen model. A summary workflow
test that changes the engine's summary defaults now changes them to other
Claude models.

## Outcomes

- The four focused tests passed (five cases, with the rejection test run for
  one and two workers).
- The single full run of `.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/unit`
  had 1,592 passed, 1 failed and 661 subtests passed. The failure was the
  summary workflow test above, which set a made-up Claude model as the
  engine default. After that test changed to other Claude models, it passed
  on its own.
- `.venv/bin/python -B scripts/check_installed_package.py` passed: 9 CLI help
  entry points, 396 taxonomy leaves, 17 asset constants, 67 provenance
  inputs, and no deferred modules.
- An independent review for critical issues found none: no broken workflow,
  provider or key mix-up, key leak, data loss or handoff-rule breach.
- The private engine parity check was not run for this task.

Open items:

- The terminal `plan` command has no per-step model options. Custom steps
  are chosen in the dashboard or passed to `batch.plan` from Python.
- A subscription CLI that is installed but refuses a model or account fails
  that call as before; only a missing CLI or a provider API refusal stops
  the job at once.
- For a GPT step by API with a provider-specific ID, the plan and results
  record the step's Codex model name, and each call record holds the
  provider model ID that was sent.
- The summary form always shows both step rows; firm page settings are
  frozen only when firm pages are planned.
- A live run with custom models needs separate owner approval.
