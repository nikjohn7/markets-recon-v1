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
| `usage`, `usage_reason`, `raw_provider_usage`, `provider_reported_cost_usd` | Available provider-reported tokens, complete usage metadata and separately reported monetary cost. Missing usage is null with a reason. An explicitly reported zero is retained. |
| `estimated_api_equivalent_cost`, `actual_expenditure` | Null: neither estimate tables nor actual billing reconciliation are implemented here. CLI-reported cost does not establish subscription/API expenditure. |

Statuses are `success`, `parse_error`, `parser_error`, `recording_error`, `engine_error`,
`runner_error` and `timeout`. Exhausted repairs retain all failed attempts.
Claude JSON result envelopes and Codex JSONL events are unwrapped for the
stage parser while their original stdout remains unchanged in the record.
Non-finite provider token counts and costs are unknown; non-finite numbers in
structured usage metadata become null. The original stdout preserves them.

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
