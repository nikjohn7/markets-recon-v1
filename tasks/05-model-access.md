# Task 05 - Model access

Status: Complete. Implemented and independently reviewed. Synthetic acceptance passed.

## Goal

Let the operator choose, per model family, how V1 reaches its models, so the
client can run V1 on their own setup with their own keys. `subscription` is
the existing CLI transport and stays the default. `api` sends calls directly
to the provider with an API key. Change no prompt, model default, threshold,
or interpretation.

## What was built

- **Frozen setting.** The `plan` command accepts `--claude-access` and
  `--gpt-access` independently. The `summary plan` command offers only
  `--claude-access` because both summary stages use Claude. The Python
  services `batch.plan` and `batch.plan_summary` can select access per
  family for custom stage settings. Plans record these choices in
  `marketsrecon.model_access.ModelAccess`. GPT API mode freezes the HTTPS
  base URL from `OPENAI_BASE_URL`, or OpenAI's API when unset. `--api-model STAGE=MODEL_ID`
  freezes a provider model ID for one API-mode stage. A plan that keeps both
  defaults records nothing, so its content and hash are unchanged. Plan and
  status output show the modes in use as `model_access`. Switching needs a
  new plan.
- **Keys.** `ANTHROPIC_API_KEY` and `OPENAI_API_KEY` are read from the
  environment only. A plan, start or resume in API mode fails before any
  attempt or call when a needed key is missing, or when `OPENAI_BASE_URL`
  differs from the frozen base URL. Keys never enter plans, records, status
  or errors; provider error text is scrubbed before it is raised or recorded.
- **Transport.** `marketsrecon.api_transport` sends Claude steps to the
  Anthropic Messages API and GPT steps to an OpenAI-compatible chat API
  through the official `anthropic` and `openai` SDKs, pinned in the
  requirements files. Both clients disable redirects to keep request content
  at the selected endpoint. `model_access.ModelAccessRunner` routes each request by
  engine to the CLI or API transport behind the existing runner interface,
  so authorization, call limits, workers and resume are unchanged. With
  default access the batch service keeps the engine's CLI transport as before.
- **Requests.** Effort maps to `output_config.effort` with adaptive thinking
  for Claude and `reasoning_effort` for GPT. Claude uses the CLI route's
  output-token limit. Page routes attach labelled page images from the
  reviewed page rendering, after the same private, hash-checked PDF copy
  (at most 5 per GPT call, as for Codex, and 20 per Claude call). A summary
  digest attaches its document. Every recorded input path in the prompt is
  rewritten, and an attached file must be named. Both transports use
  `transport_inputs` for private copies, hash verification and size checks.
  They also share checks for checker candidates, repair payloads and source
  ledgers. API requests have an additional provider size limit.
- **Replies and failures.** A reply must hold one complete text answer by the
  requested model, allowing a dated snapshot or vendor prefix in the reported
  name; truncation, refusal, tool use or another model fails the call. The
  SDKs' own retries are off. HTTP 429 and 5xx raise the transport's rate-limit
  error with the reported delay, so `llm.call_parsed` applies the existing
  rate-limit rule and reserves every attempt. HTTP 401, 402, 403 and 404 stop
  the unit. A structured unknown-model code or type also stops the unit on
  other non-retryable replies. Other provider errors and timeouts fail the call.
- **Records.** The attempt shape is unchanged. `transport` gains `mode` and
  `provider` for every call, and in API mode the base URL, provider model ID,
  request settings and request ID when available. HTTP errors, refused
  redirects and stream errors also record the HTTP status. `raw_stdout` holds the
  provider's JSON reply. Usage is the API's reported tokens; cost is recorded
  only when the provider reports it (for example OpenRouter's `usage.cost`).
- **Docs.** The [README](../README.md#model-access) explains how to choose
  modes, set keys and a base URL, override model IDs, and check a non-default
  model or provider on a known batch. `docs/MODEL_RECORDING.md` describes the
  new transport facts.

Known limits, recorded rather than changed here:

- Companion-note resolution (`group resolve`) still uses the subscription
  CLIs. An API-only setup can use a `group` column instead.
- A Claude API page route attaches at most 20 page images. A checker request
  that names more pages fails that call in API mode; the subscription route's
  scoped PDF has no page cap.
- API mode sends no provider-side model fallback, because a substituted model
  fails the provider check in both modes.

## Tests

`tests/unit/test_model_access.py` uses fake SDK clients that return the SDKs'
own reply types, and replaces the SDK client constructors, so no test reaches
a network.

1. A default plan has no model access field and matches an explicit
   subscription plan. The `plan` command freezes GPT API mode, the base URL
   and two stage model IDs, status shows them, and the plan's runner routes
   GPT steps to the frozen base URL with recorded-stage model IDs. A Claude
   stage ID with Claude on subscription is refused. A summary plan freezes
   Claude API mode and a firm-page model ID, and a default summary plan
   records nothing. The summary command rejects `--gpt-access` and needs no
   GPT key. Insecure GPT base URLs and malformed frozen model ID pairs fail
   with a batch error.
2. An Anthropic request built from a frozen plan carries two labelled page
   images whose hashes match the record, the notice, the stage model ID,
   adaptive thinking, the effort and the read output limit, and no local path.
   A request for 21 pages fails before reservation or SDK dispatch.
3. An OpenAI-compatible request uses the frozen custom base URL, the stage
   model ID, `reasoning_effort` and two image attachments, with no local path.
   Normalized usage and the provider-reported cost are recorded.
4. Authentication errors that echo or mask a key leave no trace of it in the
   raised errors, the records or any file in the job, and they stop the unit.
   Without its key, a plan is refused and start fails before any attempt or
   call.
5. A 429 waits for its reported delay and retries once; both attempts are
   reserved and recorded, and the success records usage with unknown cost. A
   second 429 is not retried again. A Claude stream that fails after HTTP 200
   with an overloaded event is retried like HTTP 529.
6. HTTP 408 and 409 each fail one call without waiting or retrying. On HTTP
   400, a structured unknown-model code or type stops the unit. The same
   words in the message alone fail only that call.

## Review

One independent review of the diff found no key leak, mode mix-up or
handoff-rule breach. Its findings were resolved in code:

- A Claude stream that fails after HTTP 200 reported the 200 and failed the
  call without a retry. It is now classified by its error event: overloaded
  and server errors retry like HTTP 529 and 500, and a rate-limit event like
  HTTP 429. The record keeps the 200 and the event type.
- Other SDK and network errors now fail the call as provider request errors,
  named by type only.
- The OpenAI SDK fills organization and project headers from
  `OPENAI_ORG_ID` and `OPENAI_PROJECT_ID`. They are now sent only to
  OpenAI's own API, never to another base URL.
- The timeout message now says the provider sent no data for the timeout
  period, which is what the SDK's timeout measures.

HTTP 408 and 409 still fail the call without a retry, because only 429 and
5xx count as transient.

Follow-up review found that an HTTPS endpoint could redirect a request
and its attachments to an HTTP destination. Both SDK clients now disable
redirects. A redirect is recorded as an HTTP failure.

## Verification

Initial verification ran from the repository root on 2026-12-11.

| Command | Outcome |
| --- | --- |
| `.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/unit/test_model_access.py` | 5 passed. |
| `.venv/bin/python -B -m pytest -q -p no:cacheprovider` over the transport, `llm`, plan, batch CLI and summary plan test files | 202 passed before review. |
| `.venv/bin/python -B -m pytest -q -p no:cacheprovider` over `test_model_access.py`, `test_cli_transport.py` and `test_llm.py` after the review fixes | 112 passed. |
| `.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/unit`, one full run | 1,573 passed and 661 subtests passed, with zero failures. |
| `.venv/bin/python -B scripts/check_installed_package.py` | Passed. Verified help for 8 CLI entry points, 396 taxonomy leaves, 17 asset constants, 66 provenance inputs, and the absence of deferred modules. |

After the model access review on 2026-12-11, one focused run of
`.venv/bin/python -B -m pytest -q -p no:cacheprovider` passed all 19 tests.
It covered `tests/unit/test_model_access.py` and the private document copy,
changed document and PDF hashes, and read reserve boundary in
`tests/unit/test_cli_transport.py`. The subsequent redirect change was
reviewed by inspection. The new client assertions and HTTP 307 case were
not run.

No live model call was made. A live API-mode run over the five reference
documents is a separate step that needs its own owner approval, frozen
inputs, and an approved call limit.
