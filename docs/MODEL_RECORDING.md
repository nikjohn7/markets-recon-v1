# Model-call recording

Every `llm.call` and `llm.call_parsed` requires an explicit `RecordingContext`.
Missing context errors before runner dispatch. Pipeline and standalone entry
points select their work destination and pass stage/source/chunk attribution
through their helpers. Tests inject fake runners; this feature grants no model
execution authorization.

The normal pipeline writes `work/<run-id>/model-records/` (or the equivalent
under `--out-root`). Digests reuse that run's directory. Standalone reconcile
and firm-page commands use a work directory beside their output directory;
the Python `run_reconcile` default uses `reconcile-model-records/` under the current directory, outside the pipeline work tree.
Preflight and standalone shared-evidence commands use their output's `work/`.
Python callers can select a destination with `RecordingContext.record_dir`.
Run manifests and model-stage provenance reports with a recording context list
the destination, index, current invocation's record count and directory total.
Binder and export provenance reports omit these recording details.
Model records contain source material. Store them outside the source checkout
and apply the access and retention policy for the original documents.

## Version 1 attempt schema

One `attempt-<call-id>-<attempt>.json` is written per runner invocation. Repairs
share a call ID and have increasing attempt numbers. Each file contains:

| Fields | Meaning |
| --- | --- |
| `schema_version`, `run_id`, `invocation_id`, `call_id`, `source_id`, `chunk_id`, `stage`, `upstream_lineage` | Version and caller attribution; a new invocation ID distinguishes entry point executions that share a directory. Batched stages use null source/chunk IDs and list the contributing identities or input paths. |
| `engine`, `model`, `effort`, `command`, `configuration`, `configuration_version`, `configuration_hash` | Effective request settings; an omitted provider setting is null, never guessed. |
| `prompt_file`, `prompt_file_name`, `prompt_file_hash`, `prompt_template`, `template_variables`, `template_variables_hash`, `full_prompt` | Original template, variables and exact attempt prompt, including repairs. |
| `inputs`, `inputs_hash`, `input_file_hashes`, `implementation_hash`, `code_commit` | Request content and SHA-256 versions; explicit missing input files error before dispatch. |
| `started_at`, `ended_at`, `duration_seconds`, `attempt`, `status` | UTC timestamps, monotonic duration and attempt outcome. |
| `raw_stdout`, `raw_stderr`, `exit_code`, `exception` | Original transport streams and process outcome, including partial streams on exceptions. |
| `response_text`, `raw_response_json`, `parser`, `parsed_payload`, `parse_error`, `recording_error` | Unwrapped response, original domain JSON where available, parser identity and its JSON-normalized result or error. Recording errors are reported separately from parse errors. Unknown response fields remain in `raw_response_json` and the raw streams. |
| `usage`, `usage_reason`, `raw_provider_usage`, `provider_reported_cost_usd` | Available provider-reported tokens, complete usage metadata and separately reported monetary cost. Missing usage is null with a reason. An explicitly reported zero is retained unless every GPT token count is zero. |
| `estimated_api_equivalent_cost`, `actual_expenditure` | Null: neither estimate tables nor actual billing reconciliation are implemented here. CLI-reported cost does not establish subscription/API expenditure. |

Statuses are `success`, `parse_error`, `parser_error`, `recording_error`, `engine_error`,
`runner_error` and `timeout`. Exhausted repairs retain all failed attempts.
Claude JSON result envelopes and Codex JSONL events are unwrapped for the
stage parser while their original stdout remains unchanged in the record.
Non-finite provider token counts and costs are unknown; non-finite numbers in
structured usage metadata become null. The original stdout preserves them.
A GPT report whose token counts are all zero is an unavailable measurement
in both subscription and API modes. A cache-write count in an API reply's
prompt details does not change that. An existing record with null usage
stays unknown.

`transport` records how each attempt was delivered: its `mode`
(`subscription` or `api`), `provider` (`claude-cli`, `codex-cli`,
`anthropic` or `openai_compatible`), route and attached pages. In API mode,
`raw_stdout` holds the provider's JSON reply, or the error body of a failed
request, and `transport` also records the base URL, provider model ID,
request settings and request ID when available. Only HTTP error replies,
refused redirects and stream error events include `http_status`. If a stream fails after
HTTP 200, the record keeps 200 and the `stream_error_type`. API keys are
never recorded, and error text is scrubbed of them. The field
`provider_reported_cost_usd` is null unless the provider reports a cost.

`index.json` contains `schema_version`, `run_id`, `record_count` and ordered
`attempts`. Each entry identifies its file, call/attempt, stage, source/chunk,
invocation ID, start time, status and upstream lineage. Record publication and index updates
use a directory lock plus flushed temporary files and atomic rename. A failed
index update errors visibly; rebuilding the index recovers any already
published complete record. Different run IDs cannot share a directory.
These guarantees cover ordinary writes and interrupted index updates; this
does not implement job recovery or chunk resume.

## Optimized attempts

The approved plan binds `model_access.request_policy`, per-stage models,
access routes, overrides and implementation hashes. In optimized attempts,
`configuration.request_settings` records the frozen access and policy.
`reusable_bytes` and `reusable_sha256` identify the fixed UTF-8 prefix of
`full_prompt`. The remaining bytes are the variable text before transport
path substitutions, page notices and attachment delivery. Repairs share
the prefix and retain the earlier response and validation error in the
variable portion. Baseline attempts omit these extra fields.

For Claude, the prefix goes to the appended system file or API system block.
For GPT it stays at the front of the user prompt. The transport records the
effective CLI arguments or API settings and hashes the delivered stdin or
user text as `provider_prompt_sha256`. The API settings include any cache
control, routing key or explicit mode. Explicit mode marks only the first
text block. On `document_text` the transport appends verified Markdown after
path rewriting. Reproduce it from the recorded input and document SHA-256,
with the header and end marker in `transport_inputs`. The attempt stores
no additional copy of the native file. CLI-created internal messages and
provider cache entries are outside the record.

## Usage in batch and summary status

The service counts each ledger sequence once per report. A saved outcome
counts as one request even if the job stopped before the reservation update.
A reservation without a saved outcome counts only toward `pending_reservations`
and the existing safety cap. `requests + pending_reservations` equals
`calls_used`. A failure, retry or repair with its own outcome contributes
its own measurements. Resuming retains earlier sequences. Batch usage includes
group resolution and near-leaf reconciliation. Each summary has a separate
ledger for digests and firm pages.

One request means a recorded runner attempt. It does not establish how
many network calls reached a provider. Subscription tools can report one
combined measurement across internal turns. The records cannot reliably
separate the initial prompt's cache reads from later tool reads.

The JSON `usage` object includes `totals` and lists of groups with their own
`totals` under `by_stage`, `by_provider` and `by_model`. The frozen access mode
and API model overrides identify the requested route. Group resolution
always uses subscription access.

| Measure | Calculation |
| --- | --- |
| Claude input | Add ordinary `input_tokens`, `cache_read_input_tokens` and `cache_creation_input_tokens`. The three components are uncached, read and written input respectively. Missing components leave the total unknown. |
| GPT input | Use the reported input total, including reads and any written input. Subtract `cached_input_tokens` and any explicit `cache_write_input_tokens` from the [CLI turn](https://github.com/openai/codex/blob/main/codex-rs/exec/src/exec_events.rs) to find uncached input. [Compatible API replies](https://openrouter.ai/blog/tutorials/prompt-caching-sticky-routing/) supply these details as `prompt_tokens_details.cached_tokens` and, where available, `prompt_tokens_details.cache_write_tokens`. |
| Output and reasoning | Use the reported output total. GPT reasoning tokens are a subset of output. The API field is `completion_tokens_details.reasoning_tokens`. |
| Cache reuse | `100 × sum(cache_read_tokens) / sum(input_tokens)` when every recorded request reports both and the denominator is positive. |
| Reported cost | Sum valid `provider_reported_cost_usd` values only. No billing, savings or quota estimate is derived. |

Each field sums the available values or stays null if none were reported.
`reported_counts` gives the number of contributing requests per field.
Compare it to `requests` to identify partial sums. `unknown_requests`
counts outcomes without usable token data. `partial_requests` counts the
other outcomes missing total input, cache reads or output. Optional
reasoning, writes and cost have their own coverage.

New calls record GPT cache writes in the compact ledger usage. For an
older GPT outcome without that count, the usage report takes it from the
saved record's provider metadata if the record matches its ledger entry.
Neither the ledger nor the record is rewritten. Dashboard status keeps model
record metadata and digests in memory for the eight batches whose pages
were polled most recently, keyed by file identity, size and change times.
The home page reuses that metadata without displacing it and builds no usage
report. Status checks each ledger entry against its record and each receipt
against its artifacts. Only those checks receive the retained metadata. Any
other reader gets the full saved record. Dispatch and resume still verify
directly from disk.

## Source artifacts, provenance and replay

Extraction also writes `work/<run-id>/<source-id>/candidates/chunk-<n>.json`
before evidence validation and source/chunk rebinding. The sidecar retains the
returned candidates, raw response and attempt paths. The checker writes
`checker-verdicts.json` alongside `memory.md`, with verdicts, raw response and
attempt paths. Failed calls remain available in the attempt records.

Reconcile's summary and the export report contain `## Provenance`. Digest,
firm-page and binder reports live under their output directory's
`provenance/<stage>.md`, outside the content globs consumed downstream. They
record code/configuration assets and hashes of stage input files; model stages
also list their recording index. Original machine results and summary prose
are unaffected by this reporting.
Input hash entries use numbered, sanitized basenames rather than machine
paths. Digest inputs include the run CSV and each selected source's memory
ledger, chunk manifest and native document.

To replay a completed record, resolve its recorded parser from the installed
version and pass `response_text` to it. Compare
`recording.jsonable(parser(response_text))` with `parsed_payload`; normalization
preserves dataclass values and converts tuples and integer dictionary keys to
JSON representations. This is parser replay. A full downstream replay baseline
still requires a separately authorized control run and agreed acceptance cases.
