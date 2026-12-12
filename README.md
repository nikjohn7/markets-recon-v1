# Markets Recon

Markets Recon extracts investment views from source documents and ties each
view to evidence. The Python engine includes a fixed 396-leaf taxonomy,
deterministic scoring, evidence checks, reconciliation, and spreadsheet and
Word export. This repository provides the Python engine, shared batch service,
a self-hosted dashboard, and operator and stage-level terminal commands. The application roadmap is in
the [product plan](PRODUCT_PLAN.md).

## Install

```sh
python3.11 -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/python -m pytest
.venv/bin/python scripts/check_installed_package.py
```

The tests use synthetic inputs and fake model runners. Some PDF and HTML tests
use PDF utilities or a Playwright browser when installed.

## Run the dashboard

The dashboard is a small web app over the same batch and summary services,
written for users who do not use a terminal. Set `DATA_DIR` to a private
folder outside the checkout. It holds uploads, job directories, approvals,
background run records and a small JSON batch registry.

```sh
.venv/bin/python -m marketsrecon.app --data-dir "$DATA_DIR"
```

Open `http://127.0.0.1:8000`. The app listens on localhost by default and
has no login, so keep it there or put it behind your own access control.
`--host` and `--port` change the address. A request must name the listening
host or a name given with `--allowed-host`. The home page links to a new
batch, lists recent batches and summaries, shows which model access is ready
(subscription CLI found, API key set), and explains the steps.

1. **Upload.** Choose the CSV and every file it names in one go: select them
   together, drop the folder, or upload one `.zip`. The CSV is found by its
   type and files are matched to it by file name, so folders do not matter.
   The batch name is optional; it defaults to the CSV's name and the date.
   HTML pages are turned into PDFs once, at upload, with the engine's
   print-to-PDF function (Playwright): an `.html` or `.htm` file named in
   `pdf_file`, or uploaded with the same name as a row's Markdown file,
   becomes that row's paired PDF, and an HTML file named in `local_file` is
   read as a PDF source. The batch's intake records each rendering.
2. **Check.** The check lists every problem by row in plain words, and each
   step's model, starting from the recommended settings. Recommended
   settings, All Claude and All GPT change the whole table at once, and each
   row can still be changed. Access (subscription or API) is chosen per model
   family in use.
3. **Review and start.** One screen lists the documents, models, access and
   rounds. Start writes the approval for the exact plan, with the
   recommended safety cap on model requests (editable under Advanced), and
   starts the run in a background process. "Documents processed at the same
   time" sets the worker count (default 3). With subscription access the run
   goes in rounds by default (36 documents per round): it pauses after each
   round, the overview shows for example "Round 1 of 3 finished", and
   Continue starts the next round. Results are combined once, after the last
   round. API-only batches run straight through unless rounds are chosen.
4. **Results.** Stop interrupts the background process, as Ctrl-C does in a
   terminal, and Resume continues. Results, failures and outputs are
   read-only; record review decisions in the exported spreadsheet. Summaries
   start from one form: document summaries, firm summaries too, or both plus
   a Word report.

A batch, with its summaries, or a single summary can be deleted after a
confirmation. Delete is refused while it runs. It removes that batch's
folder in the data directory, or that summary's folder, approvals and run
records, and the registry entry, and nothing else. The job ID, plan hash and
run settings are listed under Technical details at the bottom of a batch's
overview. Pages read the service's own status, so restarting the app loses
nothing. API keys are read from the app's environment and are never shown or
stored.

## Process a resumable batch

Set `JOB_DIR` to an absolute path for a private working directory outside the
checkout. Save the source CSV at `$JOB_DIR/intake/sources.csv`. Each row needs a
local Markdown file, optionally paired with a PDF, or a local PDF, which is
read as a PDF source and takes no `pdf_file`. A blank `pdf_file` means no PDF
was supplied. A filled `pdf_file` must resolve to a file. Relative `local_file`
and `pdf_file` paths resolve against the source CSV's directory, even when the
command runs from another directory. A URL is retained for citation.

```csv
firm,date,source,url,local_file,pdf_file
Example Capital,,Quarterly outlook,,markdown/outlook.md,pdfs/outlook.pdf
```

### Group companion documents

To declare groups in the CSV, add the optional `group` column. Give related
rows the same label and leave standalone rows blank. The order of the rows in
the CSV sets the reading order within each group.

For free-text grouping, save UTF-8 notes at `$JOB_DIR/group-notes.txt`. Put
one grouping instruction on each nonblank line. Preview the grouping request
before freezing the batch plan. The preview runs offline and prints the
request hash, job ID, frozen inputs, and resolver settings.

```sh
.venv/bin/python -m marketsrecon.batch_cli group preview --sources "$JOB_DIR/intake/sources.csv" --group-notes "$JOB_DIR/group-notes.txt" --job-dir "$JOB_DIR/batch"
```

After the owner reviews and approves the preview, save the owner's approval at
`$JOB_DIR/group-approval.json`. Replace the two placeholders with the exact
approved values. The grouping limit is one call.

```json
{
  "job_id": "APPROVED_JOB_ID",
  "request_sha256": "APPROVED_GROUP_REQUEST_HASH",
  "call_limit": 1
}
```

Set `GROUP_REQUEST_SHA256` to the approved request hash and resolve the notes.
The command prints resolved groups, warnings, and the receipt hash. Repeating
an approved request with a verified successful receipt reuses the receipt.
If receipt publication stops after a successful model response is saved, repeat
`group resolve` with the same request hash and approval to finish publication.
Unmatched notes, dropped sources, or a stale receipt stop the workflow. If
both the `group` column and notes are supplied, their memberships must agree.

```sh
.venv/bin/python -m marketsrecon.batch_cli group resolve --request-sha256 "$GROUP_REQUEST_SHA256" --authorization "$JOB_DIR/group-approval.json" --job-dir "$JOB_DIR/batch"
```

### Freeze, authorize, and run

Freeze and review the plan for the batch. If using group notes, add
`--group-notes "$JOB_DIR/group-notes.txt"` to bind the verified grouping and
its receipt to the plan. The batch directory is created with owner-only
access. An existing directory must already be private or be empty and
owner-controlled so its permissions can be tightened. The plan runs offline.
It prints the job ID, plan hash, ordered sources and groups, implementation
hashes, effective model and stage settings, selected outputs, the
reconciliation call allowance, and the proposed cumulative call limit.
Defaults come from the installed engine at plan time; see
[Default configuration](#default-configuration). By default the job
publishes reconciled results and spreadsheet exports. Add `--reconcile-only`
to publish reconciled results alone.

```sh
.venv/bin/python -m marketsrecon.batch_cli plan --sources "$JOB_DIR/intake/sources.csv" --job-dir "$JOB_DIR/batch"
```

After the owner reviews and approves the exact plan and call limit, save the
owner's approval at `$JOB_DIR/batch-approval.json`. Replace the string
placeholders with the exact approved values and set `call_limit` to the
approved integer. The limit covers all calls made for the job, including
grouping, reconciliation, failed calls, repairs, rate-limit retries, and
resumes.

```json
{
  "job_id": "APPROVED_JOB_ID",
  "plan_sha256": "APPROVED_BATCH_PLAN_HASH",
  "call_limit": 1000
}
```

Start the approved batch with the configured model runner.

```sh
.venv/bin/python -m marketsrecon.batch_cli start --authorization "$JOB_DIR/batch-approval.json" --job-dir "$JOB_DIR/batch"
```

Start and resume process up to three units at once by default, each in its
own worker process. Set `--workers N` to change this, for example
`--workers 6`; `--workers 1` processes one unit at a time in the command's own
process. The value is an execution setting, not part of the plan, so it can
differ between start and resume under the same approval. Every model call from
every worker is reserved against the cumulative call limit by the one
process that writes the job's records, and no call starts once the limit is
exhausted. Reconciliation and export run once, after every unit has
finished, and read the units in manifest order, so results do not depend on
the worker count or on the order in which units finish. If a unit fails, no
new unit starts; units already running finish and keep their checkpoints,
and the command then reports the failure. Ctrl-C, or stopping the command's
process, stops every worker, and each interrupted unit restarts in a new
attempt on resume.

To stay within a subscription's usage limits, add `--documents-per-round N`
to `start`. The command then processes the first round of units, at most N
documents in manifest order (a companion group is never split), and stops
with the job `interrupted` and the error `Paused between rounds: round 1 of
M finished`. Run `resume` with the same option for each next round.
Reconciliation and export run once, after the last round. A `resume`
without the option processes every remaining unit.

Run status in another terminal to inspect progress offline. Its JSON shows
job and per-source status, attempts, completed outputs, review status, output
readiness, and calls used and remaining. Each unit attempt records the worker
count of its run, and `workers` shows the count from the latest one. The
limit and remaining count are `null` until the batch approval is recorded.

```sh
.venv/bin/python -m marketsrecon.batch_cli status --job-dir "$JOB_DIR/batch"
```

### Reading model usage

The batch overview and `status` cover grouping, extraction and reconciliation.
Each summary overview and `summary status` reports just that run's document
and firm summaries. The dashboard updates during processing. Expand
Technical usage details to see individual steps, providers and models.

Both commands include `usage.totals`, `usage.by_stage`, `usage.by_provider`
and `usage.by_model`. Reused input tokens are the portion of input read
from a provider's prompt cache. Cache reuse divides those tokens by all
input tokens. A partial figure adds only the counts reported. The percentage
is unknown if either count is missing for any request or total input is zero.
Cached tokens can still count toward usage. Check the provider account for
billing and remaining subscription allowance.

Model requests count recorded attempts, including failures, retries and
repairs. The safety cap also counts reservations awaiting an outcome.
See [model recording](docs/MODEL_RECORDING.md#usage-in-batch-and-summary-status)
for the exact calculations and limits of subscription reporting.

### Resuming a batch

After an interruption, resume with the current approval for the same plan.
Start and resume verify the frozen inputs, code, prompts, and taxonomy, and
use the recorded settings. Resume reuses completed units with verified
checkpoints and restarts incomplete units. A companion group is one unit.
An interrupted reconciliation restarts in a new attempt from the verified
unit outputs and keeps the earlier attempt and its calls.

```sh
.venv/bin/python -m marketsrecon.batch_cli resume --authorization "$JOB_DIR/batch-approval.json" --job-dir "$JOB_DIR/batch"
```

When `state.outputs_ready` is `true`, the authoritative results are at
`$JOB_DIR/batch/reconciled/results.json`. If export was selected, the results
and failures have matching CSV and XLSX files under `$JOB_DIR/batch/exports`.
A job can have ready outputs and `partially_failed` status when it accounted
for source failures in the published results.

## Default configuration

A new batch plan freezes the production profile below, and the plan output
shows every effective value. The operator `plan` command chooses
[model access](#model-access). Its only model override is
`--api-model STAGE=MODEL_ID`, which sets the provider model ID for a stage
using API access. The dashboard can choose each step's model family, model
and effort ([models per step](#models-per-step)). From Python, pass
`ExtractionSettings` to the service's `batch.plan`.

| Stage | Engine | Model | Effort | Notes |
| --- | --- | --- | --- | --- |
| Analyze | codex | `gpt-6.2-sol` | high | Revised qualifier prompt |
| Checker | claude | `claude-opus-5-5` | high | Checker context off |
| Arbiter | claude | `claude-sonnet-5-5` | high | |
| Quote visual check | claude | `claude-haiku-5-5` | high | |
| Qualifier visual check | claude | `claude-haiku-5-5` | high | Uses the quote visual check settings |
| Shared-evidence gate | codex | `gpt-6.1-terra` | high | Gate on |
| Batch reconciliation | codex | `gpt-6.2-sol` | medium | Near-leaf step only, qualifier mode |
| Summary digests | claude | `claude-sonnet-5-5` | medium | Frozen in the summary plan |
| Summary firm pages | claude | `claude-sonnet-5-5` | high | Frozen in the summary plan |

- **Text layout.** Markdown is read with the `whole_document` layout, split
  near a 30,000-character target with a 40,000-character maximum.
- **Qualifier extraction.** Analysis uses the revised qualifier prompt
  (`prompts/analyze_qualifiers_revised.md`). Its qualifier visual check reads
  at most 5 PDF pages per source, each page once, with no repair or
  rate-limit retry.
- **Reconciliation.** The exact-leaf rule stays model-free. Only the
  near-leaf step calls the model, under the batch approval and call limit.
- **Binder.** A summary plan that includes the binder formats its Markdown
  with nested bullets, subheadings, and inline code spans by default. Add
  `--no-format-markdown` to turn it off.
- **Call limit.** The proposal allows 20 calls per Markdown chunk under the
  plan's text layout and 20 per possible chunk of flagged PDF pages. For a
  paired PDF, the plan counts physical pages and allows half that number of
  chunks, rounded up. For example, a nine-page PDF could have five separate
  chunks if only the odd pages are flagged. An empty or unreadable PDF counts
  as one chunk. The proposal also includes grouping calls and two passes of
  near-leaf requests with repairs, one request per four sources per pass.

The default model transport runs one CLI process per call:

- Each call runs from a new private working folder with an allowlisted
  environment and receives its prompt on stdin.
- A Claude call that reads PDF pages may read only a scoped PDF. It keeps the
  original page count, and only the requested pages carry content. Page
  routes first check the PDF against its recorded hash.
- A Codex call that reads PDF pages receives labelled page images instead,
  at most 5 per call.
- A summary digest may read only a private copy of its source document.
- Size guards refuse oversized requests before launch, and output checks
  reject truncated, tool-using, or substituted-model responses.
- A rate-limited call waits for the reported delay and runs again once from
  its initial prompt, using one of the call's attempt slots. Qualifier page checks are not
  retried. Summary digests and firm pages instead restart the whole call, up
  to three times, with a fresh repair budget. Every attempt counts toward the
  call limit.

Start and resume require the frozen engine hashes. A completed batch with a
readable plan and verified outputs can still supply a new summary run after
an engine update. Unsupported plan schema versions fail explicitly.

## Optimized requests

Batch and summary plans default to `--request-mode baseline`. To try the
optimized layout, add `--request-mode optimized` to `plan` or `summary plan`,
or choose **Advanced → Model requests → Optimized** on the corresponding
setup form. The Python services accept `request_mode="optimized"`. Each
plan freezes its choice independently. A change requires a new plan and
approval. Group-note resolution keeps its separate baseline request.

Optimized requests put fixed instructions first and compact the JSON sent
to models. Source material, rolling notes, evidence, page mappings and
repair data stay outside the reusable instructions. The order can affect
judgments. Evaluate quality and reported usage on an approved comparison
before changing defaults. No request warms the cache or continues a
conversation across documents. No summary results are shared between runs.

| Route | Optimized behavior |
| --- | --- |
| [Claude Code](https://code.claude.com/docs/en/cli-reference) | Append a private file of fixed instructions with `--append-system-prompt-file` and move changing system context with `--exclude-dynamic-system-prompt-sections`. Keep the default system guidance and send variable text on stdin. |
| [Anthropic Messages](https://platform.claude.com/docs/en/build-with-claude/prompt-caching) | Mark just the static system block with ephemeral `cache_control` for five minutes on supported models. Documents and images remain in the user message. |
| [Codex CLI](https://developers.openai.com/codex/noninteractive/) | Keep a fresh ephemeral process and put the stable prefix before page mapping and request data on stdin. The CLI manages provider caching. |
| [OpenAI Chat Completions](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create) | Only on OpenAI's endpoint, selected earlier models such as GPT-5.5 get a stable `prompt_cache_key`. Listed GPT-5.6 and later models get explicit `prompt_cache_options` with one `prompt_cache_breakpoint` on the reusable text. Other IDs and compatible endpoints get the ordered prefix without cache parameters. |

Use CLI versions that support the flags above. The Claude replacement
prompt boundary is unnecessary because only fixed instructions are appended.
CLI-managed context may still vary. The application requests no extended
retention. Provider and account defaults still apply, including GPT-5.5's
provider-defined retention.

Providers decide eligibility. Claude 5.5 models require at least 512 tokens
and [OpenAI's caching guide](https://developers.openai.com/api/docs/guides/prompt-caching)
lists 1,024 visible tokens for GPT-5.6 and later. Short stages may see no
reuse. Neither route pads inputs. Five-minute Anthropic writes and standard
30-minute OpenAI explicit writes can cost 1.25 times ordinary input.
Cache hits, fewer subscription turns and net savings are unverified.
See [model recording](docs/MODEL_RECORDING.md) for usage and audit fields.

## Model access

Each plan freezes how each model family is reached. Claude steps (checker,
arbiter, visual checks, summary digests and firm pages) and GPT steps
(analysis, shared-evidence gate, near-leaf reconciliation) each use one of
two modes:

- `subscription`, the default, runs the signed-in Claude and Codex CLIs
  through the transport described in
  [Default configuration](#default-configuration).
- `api` calls the provider directly with an API key from the environment.
  Claude steps use the Anthropic Messages API with `ANTHROPIC_API_KEY`.
  GPT steps use an OpenAI-compatible chat API with `OPENAI_API_KEY`, which
  covers OpenAI, OpenRouter and other compatible providers.

Choose the modes when freezing the plan. They can be mixed, for example
Claude by subscription and GPT by API:

```sh
export OPENAI_API_KEY=...            # read from the environment, never stored
export OPENAI_BASE_URL=https://openrouter.ai/api/v1   # optional; OpenAI's API when unset
.venv/bin/python -m marketsrecon.batch_cli plan --sources "$JOB_DIR/intake/sources.csv" --job-dir "$JOB_DIR/batch" \
  --claude-access subscription --gpt-access api \
  --api-model analyze=openai/gpt-6.2-sol --api-model evidence=openai/gpt-6.1-terra --api-model reconcile=openai/gpt-6.2-sol
```

- **Keys.** Set `ANTHROPIC_API_KEY` for `--claude-access api` and
  `OPENAI_API_KEY` for `--gpt-access api` in the environment of `plan`,
  `start` and `resume`. Keys are never written to the plan, call records,
  status or error messages. A plan, start or resume in API mode with a
  missing key fails before any model call. Only a family that at least one
  step uses needs access: a plan whose steps all use GPT records Claude as
  `subscription` and never asks for `ANTHROPIC_API_KEY` or the Claude CLI.
- **Base URL.** GPT API mode requires HTTPS for every endpoint, including
  local gateways. The plan freezes `OPENAI_BASE_URL` or, when unset,
  `https://api.openai.com/v1`. If `OPENAI_BASE_URL` is later set to a
  different URL, start and resume fail. Freeze a new plan to change it.
  Both API clients refuse redirects. Use the provider's final endpoint.
- **Model IDs.** API mode sends each stage's planned model ID unless
  `--api-model STAGE=MODEL_ID` names the provider's ID for that stage, for
  example for OpenRouter's vendor-prefixed names. Repeat it per stage. Batch
  stages are `analyze`, `checker`, `arbiter`, `quote_visual` (which also
  covers the qualifier visual check), `evidence` and `reconcile`; summary
  stages are `digest` and `firm_page`. A stage's family must be in API mode.
  A Claude model ID must be one of the Claude models listed under
  [models per step](#models-per-step). A GPT model ID can be any provider
  name that does not name a Claude model.
- **Effort.** Each stage's effort maps to the provider's setting:
  `output_config.effort` with adaptive thinking for Claude, and
  `reasoning_effort` for GPT.
- **Pages and documents.** A step that reads PDF pages attaches the requested
  pages as labelled page images, rendered as in subscription mode, at most 5
  per GPT call and 20 per Claude call. Claude attaches the digest document
  unless verified Markdown is supplied inline. The transport rewrites local
  input references before adding any inline source bytes.
- **Retries and limits.** A rate limit (HTTP 429) or transient server error
  (HTTP 5xx) waits for the provider's reported delay and is retried by the
  same rule as in subscription mode. Every attempt counts toward the
  approved call limit. A rejected key, missing permission or credit, or
  unknown model stops the whole job at once, as does a subscription CLI that
  is not installed: no further call starts, calls already running with other
  workers finish recording, and the job is `interrupted` with the provider's
  message (`Model access refused: ...`). No document is marked failed, so
  resume continues after the key or access is fixed; a wrong model needs a
  new plan. Authorization, call limits, workers and resume work as in
  subscription mode.
- **Records.** Each attempt records its mode, provider, base URL, provider
  model ID and the provider-reported token usage. Cost is recorded only when
  the provider reports it, as OpenRouter does; otherwise it is unknown.

`status` shows the modes in use as `model_access`. Switching modes, the base
URL or a model ID needs a new plan. Baseline subscription plans omit
model access settings. Resolving companion group notes (`group resolve`) still uses
the subscription CLIs; in an API-only setup, use a `group` column in the
source CSV instead.

### Models per step

Each step's frozen settings hold its engine (model family), model and
effort. The production profile in
[Default configuration](#default-configuration) is the default, and a plan
with no choices freezes exactly that profile. A plan can instead give any step
either family, so a client with only one provider, for example only a Codex
subscription, can run every step on that family. The models a step may use
depend on its family and that family's access mode
(`marketsrecon.model_access.family_models`):

| Family | Access | Models |
| --- | --- | --- |
| Claude | subscription or API | `claude-opus-5-5`, `claude-sonnet-5-5`, `claude-haiku-5-5` |
| GPT | subscription | The Codex CLI models in `marketsrecon.llm.CODEX_MODELS` |
| GPT | API | Any provider model ID, because OpenAI-compatible providers name models differently |

The batch service checks every step when the plan is frozen and on every
later command, so the terminal command and the dashboard get the same
checks. A model of the other family, for example `claude-opus-5-5` on a GPT
step, fails before approval with a sentence that names the step. For a GPT
step by API, the plan keeps a Codex model name as the step's engine model and
freezes the provider's ID as that step's API model ID.

In the dashboard, the **Models** section of a new batch offers
**Production profile** (shown read-only) or **Custom**: one row per step
(extraction, checker, arbiter, visual check, shared evidence, near-leaf
reconciliation, and group resolution when group notes are used) with Family,
Model and Effort. The Model list shows only the models valid for the row's
family and access mode, or a text box for GPT by API. **All Claude** and
**All GPT** set every row to one family. Access choices appear only for
families in use. Group resolution always runs through the subscription CLI
of its family. The new summary page offers the same choice for source
digests and firm pages. A custom plan shows "Differs from the production
profile; results may differ from earlier batches.", and the plan and
approval screens list each step's frozen model.

Non-default models or providers can change extraction quality. Before relying
on a new mode, provider or model ID, run it on a batch with known results and
compare the outcome.

## Summarize a completed batch

A summary run produces per-source digests from a batch's authoritative
results. The plan can also include firm pages and a Word binder. Each summary
run has its own approval and call limit. It leaves the batch's records intact
and never repeats extraction or reconciliation. The reconciled results stay
available for review while summaries are pending.

### Freeze a summary plan

A summary plan can be created once the batch status is `completed` or
`partially_failed` and `state.outputs_ready` is `true`. Choose a summary ID of
up to 63 lowercase letters, digits, and hyphens that starts with a letter or
digit, such as `client-binder`. A batch can have several summary plans, each
with its own ID and records.

```sh
.venv/bin/python -m marketsrecon.batch_cli summary plan --summary client-binder --job-dir "$JOB_DIR/batch"
```

By default the plan runs all three stages: digests, firm pages, and the
binder. Add `--through digests` or `--through firm-pages` to stop after that
stage. Add `--title TEXT` to set the binder title. The binder formats nested
bullets, subheadings, and inline code spans by default; add
`--no-format-markdown` to keep the Markdown as plain text. `--title` and
`--format-markdown` are refused when the binder stage is not selected.
The `summary plan` command chooses [model access](#model-access) independently
of the batch plan. Both `digest` and `firm_page` use Claude by default.
Choose the mode with `--claude-access` and, in API mode, set provider IDs
with `--api-model`. The dashboard's new summary page can also give either
stage a GPT model ([models per step](#models-per-step)).

With optimized requests, a digest can take a hash-verified native Markdown
document directly as UTF-8 text. Claude uses a single tool-free CLI turn
when it fits. A larger document can still use the restricted Claude read
or API attachment within the existing context and output reserves. PDFs
and rendered HTML keep their existing routes. GPT digests require native
Markdown that fits in one request. The terminal options are
`--request-mode optimized --digest-gpt subscription` or
`--request-mode optimized --digest-gpt api` (requires `OPENAI_API_KEY`).
They select the default GPT model at the digest effort. The API option
also accepts `--api-model digest=MODEL_ID`. Unsupported inputs fail before
sending, without truncation or provider switching. Firm pages in either
mode take their outlook periods from the sources and omit an unclear year.

The plan runs offline and prints the summary plan hash, batch job ID, summary
ID, and the frozen plan. The plan freezes the batch plan hash, the verified
reconciliation receipt, the hash and content version of the authoritative
results, the selected stages, the included sources and expected firm pages,
the digest and firm-page engine, model, and effort resolved from the
installed engine's defaults, the binder title and formatting option, the code
and prompt hashes, and a proposed cumulative call limit. The proposed limit
covers every digest and firm page running in full twice, with repairs.
Sources that failed without a document in the results are not summarized.
Repeating the command with the same options returns the same plan, and also
completes a plan whose creation was interrupted. Different options for an
existing summary ID are refused; use a new summary ID. Start, status, and
resume for a summary ID without a plan fail with `No summary plan exists for
summary ID <id>; run summary plan first`.

### Authorize, run, and resume

After the owner reviews and approves the exact summary plan and call limit,
save the owner's approval at `$JOB_DIR/summary-approval.json`. Replace the
string placeholders with the exact approved values and set `call_limit` to the
approved integer. The approval binds to the summary plan hash, not the batch
plan hash. The limit covers all calls made for this summary plan, including
failed calls, repairs, retries, and resumes, and is separate from the batch
limit.

```json
{
  "job_id": "APPROVED_JOB_ID",
  "summary_id": "client-binder",
  "plan_sha256": "APPROVED_SUMMARY_PLAN_HASH",
  "call_limit": 100
}
```

Start the approved summary run with the configured model runner. Start runs
only a queued summary plan; after it has started, use resume. Missing or
mismatched approval stops the run before any model call. When the call limit
is exhausted, the run stops with an error, and resume makes no further call
until the owner approves a higher limit for the same summary plan. An
interrupted command exits with status 130 and keeps the finished work.

```sh
.venv/bin/python -m marketsrecon.batch_cli summary start --summary client-binder --authorization "$JOB_DIR/summary-approval.json" --job-dir "$JOB_DIR/batch"
```

Summary start and resume take the same `--workers N` option, with the same
default of three. Up to N digests run at once, followed by up to N firm pages
at a time if the plan includes them. When the binder stage is selected, the
service builds the binder once, after verifying every firm page. Digest and
firm page attempts record the worker count, and summary status shows it as
`workers`.

To stay within a subscription's usage limits, add `--documents-per-round N`
to `start`. The command then processes the first round of units, at most N
documents in manifest order (a companion group is never split), and stops
with the job `interrupted` and the error `Paused between rounds: round 1 of
M finished`. Run `resume` with the same option for each next round.
Reconciliation and export run once, after the last round. A `resume`
without the option processes every remaining unit.

Run status in another terminal to inspect progress offline. Its JSON shows
the summary state and output readiness, the selected stages, each stage's
status with completed and expected counts, each digest, firm page, and binder
item, attempts, completed stages, verified output paths by stage, any batch
binding error, and calls used, the approved limit, and calls remaining.
Pending stages show `queued` and the stage in progress shows `running`;
failed and interrupted stages show `failed` and `interrupted`. The limit and
remaining count are `null` until the summary approval is recorded.

```sh
.venv/bin/python -m marketsrecon.batch_cli summary status --summary client-binder --job-dir "$JOB_DIR/batch"
```

See [Reading model usage](#reading-model-usage) for the summary's separate
token counts, model requests and cache reuse.

After an interruption or failure, resume with the current approval for the
same summary plan. Start and resume verify the batch binding, frozen code, and
prompts, and use the recorded settings. Resume reuses digests and firm pages
with verified receipts and restarts incomplete work in a new attempt, keeping
earlier attempts.

```sh
.venv/bin/python -m marketsrecon.batch_cli summary resume --summary client-binder --authorization "$JOB_DIR/summary-approval.json" --job-dir "$JOB_DIR/batch"
```

### Summary outputs

Summary records and outputs live under
`$JOB_DIR/batch/summaries/client-binder/`. When `state.outputs_ready` is
`true`, every selected stage has published verified outputs, and the
`outputs` field of status lists their absolute paths: digest JSON files, firm
page Markdown files, and the Word binder.

A summary run and batch processing cannot run at the same time. Batch start
and resume refuse while a summary run for the batch is running. Summary plan,
start, and resume refuse while the batch job is busy, which includes batch
processing and the brief holds taken by batch status and summary planning;
retry when it is free.

If the batch's authoritative results change after the summary plan is
frozen, the summary plan is stale. Status still succeeds, reports the reason
in `binding_error`, lists no outputs, and withholds output readiness. Start
and resume fail without a model call and never build the binder. A new
summary plan, under a new summary ID, can be frozen only when the batch's
results again verify against its publication receipts.

Status and resume also verify every published summary receipt and its
artifacts. If a digest, firm page, or binder from a completed attempt, or its
receipt, is changed or missing, both commands fail with an explicit summary
error naming the item or record, and resume makes no model call.

## Export from saved results

Set `JOB_DIR` to the private working directory outside the checkout that
contains the saved batch and firm pages.

```sh
.venv/bin/python -m marketsrecon.export --results "$JOB_DIR/batch/reconciled/results.json" --out-dir "$JOB_DIR/spreadsheets"
.venv/bin/python -m marketsrecon.summarize bind --pages "$JOB_DIR/firm-pages" --out "$JOB_DIR/binder.docx" --format-markdown
```

Export creates matching CSV and XLSX files for results and failures. The binder
combines existing firm pages in filename order and keeps clickable source
links. Use `--format-markdown` for nested bullets, subheadings, and inline code
spans. Both commands run offline.

## Run engine stages individually

Prepare a source CSV with your own document paths. A Markdown source may have
a paired PDF.

```csv
firm,date,source,url,local_file,pdf_file
Example Capital,,Quarterly outlook,,inputs/outlook.md,inputs/outlook.pdf
```

Set `JOB_DIR` to a private working directory outside the checkout. Run extraction
with the approved model setup and keep `source_records.json` alongside
`output.csv`.

```sh
.venv/bin/python -m marketsrecon.run --sources inputs/sources.csv --run-id batch --out-root "$JOB_DIR"
.venv/bin/python -m marketsrecon.reconcile --outputs "$JOB_DIR/batch/output.csv" --out-dir "$JOB_DIR/batch/reconciled" --no-llm
```

The reconciliation command applies the deterministic rule to calls for the
same firm and leaf. The optional `--near-leaf` stage uses a model to review
related leaves. Use `--help` on each command to see its options.

Generate summaries from the same results file used for export.

```sh
.venv/bin/python -m marketsrecon.summarize digest --run "$JOB_DIR/batch" --results "$JOB_DIR/batch/reconciled/results.json" --out-dir "$JOB_DIR/digests"
.venv/bin/python -m marketsrecon.summarize firmpages --digests "$JOB_DIR/digests" --results "$JOB_DIR/batch/reconciled/results.json" --out-dir "$JOB_DIR/firm-pages"
```

Review flagged results and regenerate summaries after a material review change.

Extraction, model-assisted reconciliation, and summary generation need a
configured and authorized model runner. The default transport calls the
signed-in Claude and Codex CLIs as described in
[Default configuration](#default-configuration); batch and summary plans can
use the provider APIs instead, as described in [Model access](#model-access). PDF OCR and saved HTML rendering also need their
respective system tools. Use the offline commands above to work from saved
machine results and firm pages.

- [Spreadsheet output guide](docs/OUTPUT_GUIDE.md)
- [Authoritative results contract](docs/RESULTS_CONTRACT.md)
- [Model-call records and provenance](docs/MODEL_RECORDING.md)

## Development

See [current state](STATE.md), [Task 01, Shared resumable batch runner](tasks/01-resumable-batch-runner.md),
[Task 02, Batch summaries and binder](tasks/02-batch-summaries.md),
[Task 03, Production defaults and model transport](tasks/03-production-defaults.md),
[Task 04, Parallel processing units](tasks/04-parallel-units.md),
[Task 05, Model access](tasks/05-model-access.md),
[Task 06, Dashboard](tasks/06-dashboard.md), and
[Task 07, Model choice per step](tasks/07-model-choice.md).
[AGENTS.md](AGENTS.md) is the shared guide for implementation and review.
