# Task 03 - Production defaults and model transport

Status: Complete. Implemented and independently reviewed. Synthetic acceptance passed; the private engine parity check is pending for the owner.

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
settings, `reconcile.run_reconcile`, and the binder formatting in
`summarize._format_markdown_paragraphs`. Work on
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

- A Claude call that reads PDF pages receives a scoped PDF in which only the
  requested pages carry content. The scoped PDF keeps the original page
  count, and every other page is blank at its original size, so physical
  page numbers stay valid. Each requested page keeps its text and renders
  identically to the original.
- Page routes first copy the PDF privately and check the copy against the
  hash the call recorded; a changed PDF stops the processing unit. Requested
  pages are attached once each, in ascending order, and each attempt records
  the requested pages and the versions of the page rendering libraries.
- A Codex call that reads pages receives labelled page images. Each image
  fits a 2,048-pixel longest side, including a 46-pixel label band that names
  the physical page. There is no fixed DPI. Images are rendered just before
  each call, at most 5 per call, and the prompt starts with a notice that maps
  the images to physical page numbers.
- The prompt names the private copy instead of the original PDF or document.
  Every form of the original path is rewritten, and the path must appear.
- A summary digest reads its whole native document through a private copy,
  with the same read permission, turn limit, and output-token limit as a
  scoped PDF read. A document changed after its hash was recorded stops
  the call before launch, as a changed PDF does. Firm pages use the text
  route.
- Every CLI call runs from a new private working folder, with the reviewed
  flags and output-token limits, an allowlisted environment, and its prompt
  on stdin. Claude's working folder is empty. Codex's holds only that call's
  page images. Codex refuses to launch while its global instruction files are
  present and non-empty.
- Provider output checks reject a stream that does not show one complete
  generation by the planned model: truncation, compaction, tool use, extra
  turns, model substitution, or a Codex startup error other than the two
  approved notices, which must match in full.
- Request-size guards check the source ledger, stdin prompt bytes, estimated
  context, page count, image bytes, and scoped-PDF request size. A summary
  digest's document counts toward the context estimate, not the stdin limit.
  A refused
  request fails that call. A request that must never be sent stops its
  processing unit: too many or reordered checker candidates, an oversized
  repair payload, an oversized command line, or a prompt that does not name
  the file to attach.
- A rate-limited call waits for the reported delay, at least one second, or
  60 seconds when none is reported, and runs again as its next attempt. The
  retry restarts from the initial prompt, even after a limited repair, and
  uses one of the call's attempt slots, so a call never makes more than one
  attempt plus its repair budget. Calls get one rate-limit retry by default, and qualifier
  page checks get none. Summary digests and firm pages instead restart the
  whole call after a rate limit, up to three times. Each restart waits for
  the reported delay and begins from the initial prompt with a fresh repair
  budget. Every attempt is recorded and reserved, so each counts toward the
  job's call limit.
- Keep job state, usage, and recovery above the transport. Record unknown
  usage as unknown, including Codex usage that reports only zeros. An
  interrupted call keeps its transport facts and partial streams in its
  attempt record.

## Response completeness

Incomplete responses trigger the call's normal repair. Interpretation of a
valid response does not change. After the last repair, an incomplete
response fails the whole request through the stage's existing failure path,
and partial verdicts are not applied.

- Checker: exactly one verdict for each submitted candidate.
- Arbiter: an explicit `winning_index` that is null or a submitted candidate.
- Shared-evidence gate: exactly one verdict for each submitted group, keeping
  only rows of that group.
- Near-leaf reconciliation: exactly one verdict for each submitted cluster,
  groups that partition its rows, a submitted canonical leaf, and a member
  primary row when a merge spans different views.

## Qualifier extraction

- Extraction uses the qualifier prompt variant with its qualifier visual
  check, with a page budget of 5.
- The qualifier visual check's engine input is the full original PDF, not a
  single-page projection. The Claude transport then shows only the checked
  page through a scoped PDF. A page check outside the source's analyzed PDF
  or its selected and analyzed pages stops the processing unit, as do a
  transport stop and a refused call reservation; only a plain recording
  failure ends the optional page checks.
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
  subheadings. Confirm that `summarize._format_markdown_paragraphs` output
  matches the reviewed rendering and cover it with a synthetic test.
- The binder stage seals a binder only after
  `summarize.verify_binder_document` confirms its title, firm headings, page
  breaks, source links, and, with formatting on, that no plain paragraph
  still fully matches a heading (three to six marks) or bullet the formatter
  converts. Backticks, underscores, and asterisks that the formatter keeps
  are accepted, as are headings written inside code spans on the same firm
  page.

## Existing plans

Decision: fail explicitly. New plans use plan schema version 2. A plan with
an earlier schema version fails on every operation, including status and
summary planning, with this message:

> This job's plan was frozen by an earlier engine version (plan version 1);
> this engine cannot run, resume, inspect, or summarize it. Freeze a new plan
> in a new job directory.

Earlier plans also pin the engine code, prompts, and taxonomy, so they could
not start or resume under the changed code in any case.

## Acceptance

Add focused synthetic tests through the service and operator CLI.

- Build a new plan with no overrides and verify it freezes exactly the
  settings in this brief, including reconciliation and summary settings.
- With fake runners, verify the transport sends scoped PDFs to Claude page
  reads and labelled page images to Codex page reads, runs each CLI from a
  private working folder with the reviewed flags, limits, environment, and
  stdin prompt, and retries a rate-limited call within its attempt budget
  with every attempt recorded.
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

Each behavior of the production profile maps to the setting or code that
reproduces it. Rows marked "Not reproduced" state why.

| Behavior | Production profile | V1 setting or code |
| --- | --- | --- |
| Analyze model | codex, `gpt-6.2-sol`, high | `run.build_parser` defaults and `run.DEFAULT_ANALYZE_CODEX_MODEL`, frozen by `batch_plan.default_extraction_settings` |
| Checker model | claude, `claude-opus-5-5`, high | `run.build_parser` and `run.run_pipeline` defaults |
| Checker once per source | One checker request covers all of a source's candidates | `run.run_pipeline` calls `run._check_candidates` once per source; the 384-candidate guard keeps the request in order |
| Checker context | Off | `run.run_pipeline(checker_context=False)`, frozen as `ExtractionSettings.checker_context` |
| Arbiter model | claude, `claude-sonnet-5-5`, high | `run.build_parser` and `run.run_pipeline` arbiter defaults |
| Quote visual check model | claude, `claude-haiku-5-5`, high | `run.build_parser` and `run.run_pipeline` quote visual defaults |
| Qualifier visual check model | Same engine, model, and effort as the quote visual check | `run._make_qualifier_page_verifier` receives the quote visual settings |
| Shared-evidence gate | On | `run.run_pipeline(evidence_gate=True)`, frozen as `ExtractionSettings.evidence_gate` |
| Shared-evidence model | codex, `gpt-6.1-terra`, high | `sharedevidence.DEFAULT_ENGINE`, `DEFAULT_MODEL`, `DEFAULT_EFFORT` |
| Codex model allowlist | Includes `gpt-6.1-terra` | `llm.CODEX_MODELS` |
| Batch reconciliation model | codex, `gpt-6.2-sol`, medium | `batch_plan.DEFAULT_RECONCILE_ENGINE`, `DEFAULT_RECONCILE_MODEL`, `DEFAULT_RECONCILE_EFFORT`, frozen as `ExtractionSettings.reconcile` |
| Summary digest model | claude, `claude-sonnet-5-5`, medium | `summarize.DIGEST_ENGINE`, `DIGEST_MODEL`, `DIGEST_EFFORT` via `summary_plan.default_digest_settings` |
| Summary firm page model | claude, `claude-sonnet-5-5`, high | `summarize.FIRMPAGE_ENGINE`, `FIRMPAGE_MODEL`, `FIRMPAGE_EFFORT` via `summary_plan.default_firm_page_settings` |
| Summary stage order | Digests run before firm pages, then the binder | `summary_plan.SUMMARY_STAGES`, the stage order from [Task 02](02-batch-summaries.md) |
| Text layout | `whole_document` | `ingest.DEFAULT_TEXT_LAYOUT`, frozen as `ExtractionSettings.text_layout` |
| Whole-document sizes | 30,000-character target, 40,000-character maximum | `ingest.WHOLE_DOCUMENT_TARGET_CHARS` and `WHOLE_DOCUMENT_MAX_CHARS`, frozen as `text_target_chars` and `text_max_chars` and checked by `ExtractionSettings.verify` |
| Analyze prompt | Revised qualifier prompt, bytes unchanged | `run.QUALIFIER_REVISED_ANALYZE_PROMPT` (`prompts/analyze_qualifiers_revised.md`, selector `revised`), frozen as `ExtractionSettings.analyze_prompt` |
| Per-call dispatch guard | Every call's stage, model, and prompt match the frozen run settings | `batch_dispatch.BatchDispatch._verify_model` checks each reservation's stage settings, code hash, and prompt file and hash against the frozen plan |
| Qualifier mode | Triggered by the qualifier prompt | `run._QUALIFIER_ANALYZE_PROMPT_NAMES`; `batch_dispatch.BatchDispatch` admits `run.QUALIFIER_VISUAL_PROMPT` for those prompts |
| Qualifier visual input | Full original PDF with one requested page; the Claude transport shows only that page | `run._make_qualifier_page_verifier` passes `VisualPdfRequest(pdf_path, (page,), True)`; `cli_transport.CliTransport._prepare_claude` builds the scoped PDF |
| Qualifier visual page budget | 5 pages per source, each page once | `run.QUALIFIER_VISUAL_PAGE_BUDGET` in `run._verify_pdf_qualifiers` |
| Qualifier visual repairs and retries | None | `run._make_qualifier_page_verifier` calls with `max_repair_attempts=0` and `rate_limit_retries=0` |
| Qualifier visual page scope | A page check must name the source's analyzed PDF and a page that is both selected and analyzed; otherwise the unit stops | `run._QualifierPageScope.require`, raising `run.QualifierScopeError` |
| Qualifier visual stop errors | A scope violation or guard failure stops the unit; a refused page-check reservation (the call cap or page allowance) skips that page | A transport stop, scope violation, or refused call reservation stops the unit so resume redoes it; only a plain recording failure ends the optional checks (`run._verify_pdf_qualifiers`) |
| Refused qualifier page-check reservation | The page is skipped | Deliberate difference: V1 stops the unit when the job's cumulative call limit or authorization refuses a qualifier page check, because the shared service's call-limit contract stops before the next dispatch, and a resume with a raised limit redoes the unit |
| Repairs | Up to 2 per call | `llm.call_parsed(max_repair_attempts=2)` default |
| Response completeness: checker | One verdict per submitted candidate, else repair | `run._complete_checker_parser` |
| Response completeness: arbiter | Explicit `winning_index`, null or submitted, else repair | `run._complete_arbiter_parser` |
| Response completeness: shared evidence | One verdict per submitted group, kept rows within the group, else repair | `sharedevidence._complete_select_parser` |
| Response completeness: near-leaf | One verdict per submitted cluster, partitioned rows, submitted canonical leaf, member primary row for mixed views, else repair | `reconcile._complete_nearleaf_parser`; duplicate `cluster_id` rejected by `reconcile.parse_nearleaf` |
| Claude flags | Stream JSON with partial messages, `--model` and `--effort`, tools off or `Read` of one file, `dontAsk` permissions, no setting sources, hooks and memory off, model pinned, MCP off, safe mode, no slash commands, no session persistence, `--input-format text`, `--autocompact 975000` | `cli_transport.claude_command` |
| Codex flags | `-a never exec`, strict config, user config and rules ignored, ephemeral JSON, read-only sandbox, `-m` and reasoning effort, host skill discovery skipped, listed features disabled, fixed provider and context settings, one `--image` per page, prompt from `-` | `cli_transport.codex_command`, `CODEX_DISABLED`, `CODEX_CONFIG` |
| Claude max turns | 1 on the text route, 12 on read routes | `cli_transport.TEXT_TURNS`, `READ_TURNS` |
| Output-token limit | Claude 128,000 on the text route, 32,000 on the scoped PDF and document read routes; Codex has no flag and its reported output must stay below 128,000 | `cli_transport.TEXT_OUTPUT_TOKENS`, `READ_OUTPUT_TOKENS`, `OUTPUT_TOKEN_ENV`; `CODEX_OUTPUT_RESERVE` in `check_codex_output` |
| Environment | Allowlisted variables plus fixed Claude settings that turn off CLI retries, fallbacks, nonessential traffic, autoupdate, and extended thinking | `cli_transport.ENV_ALLOWLIST`, `CLAUDE_ENV`, `CliTransport._environment`; other variables are not passed |
| Working folders | Empty private folder for Claude; private folder per call holding only that call's page images for Codex | `cli_transport.CliTransport.run_request` creates a new private folder (mode 0700, removed after the call) for every call, empty for every Claude call; `_prepare_codex` links the images into it |
| Prompt delivery | stdin only, never argv | `llm_watchdog.run_cli(stdin_prompt=...)` from `CliTransport.run_request` |
| Scoped PDF | Original page count; requested pages in place; other pages blank at original size; private file; requested pages keep their text and render identically | `page_render.scoped_pdf`, compared at `page_render.VERIFY_RENDER_SCALE` |
| PDF integrity before attaching | The PDF is copied privately and must match the hash the call recorded; otherwise the unit stops | `cli_transport.CliTransport._recorded_pdf`, raising `TransportStop` |
| Attached page order | Requested pages attached once each, in ascending order | `cli_transport.attached_pages` |
| Rendering library versions | Recorded with each page-reading attempt | `page_render.library_versions` via `CliTransport._page_facts` |
| Page images | Labelled RGB PNG per physical page, 2,048-pixel longest side including a 46-pixel label band, at most 5, rendered just before the call | `page_render.render_page_images`, `IMAGE_MAX_AXIS_PIXELS`, `IMAGE_LABEL_HEIGHT`, `IMAGE_MAX_PAGES` |
| Page image notice | Prompt starts with a notice mapping images to physical page numbers | `cli_transport.codex_image_prompt` |
| Path rewrite | Every raw and JSON-escaped form of the given, absolute, and resolved path is replaced by the private copy in one pass; the path must appear | `cli_transport.rewrite_path`; a missing path raises `TransportStop` |
| Document read route | Summary digest reads a private, hash-checked copy of its whole native document; a document changed after its hash was recorded stops the call | `recording.RecordingContext.document_read`, set by `summarize.digest_source`; `CliTransport._prepare_claude` and `_private_copy`, raising `TransportStop` |
| Summary firm page transport | Text route: no tools, 1 turn, 128,000 output tokens | `summarize.write_firm_page` sets no document read; `cli_transport.claude_command` text route |
| Codex global instructions | Launch refused while `AGENTS.md` or `AGENTS.override.md` in the Codex home is present and non-empty | `cli_transport.CliTransport._check_codex_home` |
| Provider output checks: Claude | One successful result by the planned model, within the turn limit, no permission denials, complete stop reason, no truncation or compaction, output within the limit | `cli_transport.check_claude_output` |
| Provider output checks: Codex | Exactly one tool-free turn by the planned model, a non-empty answer, only the two approved startup notices matched in full, no fallback or compaction diagnostics, output below the reserve | `cli_transport.check_codex_output`, `CODEX_STARTUP_NOTICES`, `CODEX_STDERR_PROBLEMS` |
| Size guard: source ledger | At most 96,000 bytes; call fails | `cli_transport.LEDGER_BYTES` in `CliTransport.check_request`, raising `CallRejected` |
| Size guard: Claude request | At most 840,000 stdin bytes; a single-read estimate below 975,000 that also counts a summary digest's document bytes; call fails | `cli_transport.CliTransport._claude_size`, `STDIN_BYTES`, `CLAUDE_COMPACTION` |
| Size guard: Codex request | At most 840,000 stdin bytes, 475,000 estimated context, 5 images, and 30,000,000 image bytes; call fails | `cli_transport.CliTransport._codex_size`, `CODEX_CONTEXT`, `IMAGE_MAX_BYTES` |
| Size guard: scoped PDF request | Encoded request at most 128,000,000 bytes; call fails | `cli_transport.API_REQUEST_BYTES` in `CliTransport._prepare_claude` |
| Size guard: checker candidates | At most 384, indexed in order; unit stops | `cli_transport.CHECKER_CANDIDATES` in `CliTransport.check_request`, raising `TransportStop` |
| Size guard: repair payload | Previous response at most 300,000 bytes, error at most 4,000 bytes; unit stops | `cli_transport.REPAIR_RESPONSE_BYTES`, `REPAIR_ERROR_BYTES` |
| Size guard: command line | Arguments and environment within the system limit with 16,384 bytes of headroom; unit stops | `cli_transport.CliTransport._check_argv`, `ARGV_HEADROOM_BYTES` |
| Guard timing | Checks that need no files run before the call is reserved | `llm.call_parsed` calls `CliTransport.check_request` before `context.reserve_attempt` |
| Rate-limit detection | Rate-limit text patterns searched over stderr and the whole serialized provider error event, never model text | `cli_transport.rate_limit_delay`, `RATE_LIMIT_PATTERN` (`rate[_ -]limit`, `usage[_ -]limit`, too many requests, hit your limit) over stderr and each serialized error event |
| Numeric 429 detection | A bare 429 anywhere in the serialized error event counts | Deliberate difference: a 429 counts only in an error event's error, message, or result strings (for every error event), in stderr, or as an explicit `status`, `status_code`, or `api_error_status` of 429, so a numeric field such as `duration_ms: 429` never reads as a rate limit |
| Rate-limit delay | Reported retry-after seconds, at least 1, else 60 | `cli_transport.RETRY_AFTER_PATTERN`, `DEFAULT_RATE_LIMIT_DELAY` |
| Rate-limit retries | One by default, restarting from the initial prompt in one of the call's attempt slots (at most 1 + repairs); none for qualifier page checks; every attempt recorded and reserved | `llm.call_parsed(rate_limit_retries=1)`; attempt status `rate_limited` with `rate_limit_wait_seconds`; `batch_dispatch._OUTCOMES` |
| Wait after the final rate limit | The call waited once more before failing | Deliberate difference: V1 fails the call after the final rate-limited attempt without a further wait. The extra wait changed no outcome, so dropping it is harmless |
| Summary rate-limit restarts | Digests and firm pages restart the whole call up to three times, each after the reported delay, from the initial prompt with a fresh repair budget | `summarize.SUMMARY_RATE_LIMIT_RETRIES = 3` and `SUMMARY_RATE_LIMIT_RESTARTS = True`, through `llm.call_parsed(rate_limit_restarts=...)` |
| Usage | Provider-reported usage; Codex all-zero usage is unknown | `llm._record_usage` |
| Call recording | Canonical command and the launched transport recorded separately; private folder shown as a placeholder; an interrupted call keeps its transport facts and partial streams | `llm._record_transport`; `record["transport"]` with `cli_transport.CALL_DIR_PLACEHOLDER`; `CliTransport.run_request` |
| Watchdog | Claude 600 s then 180 s grace; Codex 1,200 s then 300 s grace | `llm_watchdog.WATCHDOG_LIMITS` |
| Reconciliation arguments | Model on, near-leaf on, qualifier mode, reconciliation model settings | `batch_publish._write_reconciliation` calls `reconcile.run_reconcile` with the frozen `ExtractionSettings` reconciliation fields |
| Near-leaf only | The exact-leaf rule stays model-free; only near-leaf judgments call the model, in batches of at most 8 clusters and 40 rows | `batch_dispatch.BatchDispatch.bind` rejects other stages from a reconciliation attempt (`NEARLEAF_STAGE`); `reconcile.NEARLEAF_BATCH_MAX_CLUSTERS`, `NEARLEAF_BATCH_MAX_ROWS` |
| Reconciliation scope gate | Not part of the profile: the reconciliation that produced the reviewed results calls the model only for near-leaf judgments | `reconcile.run_reconcile` with the frozen arguments makes no scope-gate call, and `batch_dispatch.BatchDispatch.bind` admits only near-leaf calls from reconciliation |
| Reconciliation call accounting | Calls need the batch approval, are reserved under the single writer, and count toward the call limit | `batch_dispatch.BatchDispatch.for_batch` and `bind`; `batch_dispatch.read_calls` |
| Reconciliation records and resume | Attempts recorded in the job's attempt area; an interrupted reconciliation restarts in a new attempt from verified unit receipts and keeps earlier attempts | `batch_publish._verify_reconcile_recordings`, `batch_units.verify_recordings`, `batch_publish.verify_publications` |
| Unit recording verification | A sealed unit attempt always needs its recording index; only a reconciliation attempt with no near-leaf call may seal without one | `batch_units.verify_recordings(index_optional_without_calls=...)` |
| Reconciliation results label | Job ID as the results label and `batch_id` in every attempt | `batch_publish._write_reconciliation` passes the job ID to `reconcile.write_outputs(results_label=...)`; near-leaf model records keep the attempt ID as their run ID |
| Reconciliation outputs | Near-leaf audit and coverage review published with the results | `batch_publish._NEARLEAF_FILES` |
| Call limit | Call caps approved by the owner before each run | V1 uses one cumulative owner-approved limit per batch plan and per summary plan, enforced on every reservation; `batch_plan.proposed_call_limit` proposes two full passes with repairs plus `batch_plan.reconcile_call_allowance` (two passes, 1 + 2 repairs, one request per four sources) |
| Binder formatting | Subheadings, inline code spans, and nested bullets | `summarize._format_markdown_paragraphs`; on by default with the binder stage in `summary_plan.build_summary_plan`; `--no-format-markdown` in `batch_cli` |
| Binder verification | Binder checked against its firm pages before it is sealed | `summarize.verify_binder_document`, called by the summary binder stage in `summary_pages`; with formatting on, a Normal paragraph fails only when it still fully matches the formatter's heading or bullet pattern (`summarize._unconverted_markdown`), and a code-span heading is accepted only for the page that wrote it |
| Binder Markdown leftover rule | Any paragraph containing `**`, `__`, `](`, a backtick, a heading or bullet mark, or a numbered item fails | Deliberate difference: that rule rejects text the reviewed formatter keeps, such as a lone backtick, `__init__`, or an unbalanced `**`, so a firm page with ordinary prose characters would stop the binder stage on every resume. V1 flags only unconverted headings and bullets and accepts headings written inside code spans, matched per page (`summarize._formatted_plain_texts`) |
| Parallel processing units | Several units processed at once, with a cross-process check and lock around CLI use | Not reproduced; the job's single-writer guard admits one processing command, and units run one at a time. Parallel units and summary items are a later delivery item in the [product plan](../PRODUCT_PLAN.md) |
| CLI version pinning and billing checks | Pinned CLI versions and account billing checks before a run | Not reproduced in code; account, billing, and CLI version checks for the chosen access route belong to the model-access delivery item in the [product plan](../PRODUCT_PLAN.md). V1 records the transport facts of every call |
| Page image timing | Images fixed before the run | Not reproduced; images are rendered just before each call from the PDF bytes frozen in the plan. The rendering libraries are pinned in `requirements.txt`, their versions are recorded per call, and each image's hash and size are recorded in the attempt |
| Per-stage and per-engine call caps | Separate caps by engine, stage, and run portion | Not reproduced; the shared batch service uses one cumulative owner-approved limit per batch plan and per summary plan, and the authorization bounds every call |
| Near-leaf rate-limit retry | The reviewed reconciliation results were built without a rate-limit retry | Not reproduced; near-leaf calls get the default single rate-limit retry like every other stage, so one rule governs all batch calls |
| Office file canonicalization | Fixed archive timestamps and document dates in exported workbooks and the binder | Not reproduced; V1 seals exports and the binder by hash in their receipts |
| PDF path named in prompts | The original PDF location | Not reproduced; prompts name the job's verified work copy of the PDF, because V1 freezes inputs in the job, and page routes rewrite it to the private copy |
| Summary concurrency | Several summary calls at once | Not reproduced; summary items run one at a time. Parallel summary items belong to the parallel-units delivery item in the [product plan](../PRODUCT_PLAN.md) |
| Codex diagnostics and page labels | Fixed stderr problem patterns and the label layout on narrow pages | Kept identical: `cli_transport.CODEX_STDERR_PROBLEMS` and `page_render.render_page_images` |
| Exhausted repairs | An incomplete response after the last repair fails the whole request | Kept identical: the stage's existing failure path handles the request, and partial verdicts are not applied |

## Verification

Commits:

- docs(plan): specify production defaults and model transport
- feat(summary): format the binder's Markdown by default
- feat(batch): freeze the production profile in new plans
- feat(llm): call the model CLIs through a reviewed transport
- feat(engine): repair incomplete checker, arbiter and judgment responses
- feat(batch): reconcile with the frozen near-leaf model step
- fix(batch): keep batch identity and attempt budgets across retries
- fix(llm): tighten transport checks from independent review
- fix(batch): stop units on page-check stops and verify the binder
- fix(summary): accept formatter output in binder verification
- fix(llm): detect rate limits across the whole provider error event
- docs(plan): record production defaults verification

Checks, run from the repository root:

- `.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/unit`: 1,538
  passed and 661 subtests passed, with no failures or skips.
- `.venv/bin/python -B scripts/check_installed_package.py`: passed with
  "PASS: 8 CLI help entry points; 396 leaves; 17 asset constants; 63
  provenance inputs; no deferred modules".

The synthetic acceptance tests use fake runners and make no live model calls.
A new plan with no overrides freezes every setting in the defaults table,
including the text sizes, revised qualifier prompt, reconciliation settings,
and reconciliation call allowance, and the plan command shows every effective
value. Transport tests give Claude page reads a scoped PDF that keeps physical
page numbering and shows only the requested pages, and give Codex page reads
labelled page images that fit the reference size in that call's own folder.
They check the empty private Claude folder, the reviewed flags, environment,
and stdin prompt, the Codex global-instruction refusal, and the digest's
private document copy. Provider output check failures become engine errors,
and all-zero Codex usage is recorded as unknown. Size guards that need no
files refuse requests before reservation and launch, a scoped PDF outside the
document fails its call after reservation, and an oversized repair payload
stops the unit.
Page routes attach unsorted or repeated pages once each in ascending order,
and a PDF changed after its hash was recorded stops before launch. A scoped
page that renders differently is refused, and an interrupted call keeps its
transport facts and partial streams. Rate-limit tests cover one recorded retry
within the attempt budget, a failure on the second limit, no retry for calls
without repairs or for qualifier page checks, a limited repair that restarts
from the initial prompt without extending the budget, detection from
diagnostics only, and summary restarts with a fresh repair budget. The qualifier visual check reads the full
original PDF, and the revised prompt's bytes match the reviewed prompt. A
qualifier page check outside the analyzed scope, or one refused by the call
limit, stops the unit, and resume completes it.
Incomplete checker, arbiter, shared-evidence, and near-leaf responses are
repaired, complete responses are unchanged, and a response still incomplete
after the last repair fails the whole request through the stage's existing
failure path without applying partial verdicts. Reconciliation calls are reserved against the batch approval and
cumulative limit, only near-leaf judgments dispatch, an interrupted
reconciliation resumes in a new attempt, a prepared one is promoted without
new calls, and a resumed run keeps the batch identity of an uninterrupted run.
Binder formatting matches an independent two-pass rendering and is on by
default with the binder stage. Binder verification rejects a binder whose
headings, breaks, links, or unconverted headings and bullets differ from its
pages, accepts characters the formatter keeps, and a binder that fails it is
never sealed. Status, start, resume, and summary planning
fail explicitly for a version-1 plan, as recorded under
[Existing plans](#existing-plans), and make no model call.

The [Task 01](01-resumable-batch-runner.md) batch-versus-standalone
comparisons pass with the new defaults on both sides. The 105-source batch
matches the standalone engine and its exports, including one near-leaf call.
Interleaved companions keep the standalone audit order. A near-leaf merge
batch matches the standalone engine, with one merged and one superseded row.

Pre-commit scan from [AGENTS.md](../AGENTS.md): only references to existing
briefs in `tasks/` matched.

Independent review: three independent reviews covered the transport, the
batch service and engine, and a separate re-derivation of the production
profile parity. Fixed in code: rate-limit retries restart from the initial
prompt within the shared attempt budget; page routes check the PDF against
its recorded hash, attach pages in ascending order, require scoped pages to
render identically, and record the rendering library versions; Codex startup
notices must match in full; rate-limit detection ignores model text and
numeric fields that merely equal 429;
the path rewrite runs in one pass; the stdin limit counts only stdin bytes
and a digest's document counts toward the context screen; interrupted calls
keep their transport facts; the private folder path is resolved; qualifier
page-check stops and scope violations stop the unit; the comparisons use the
plan's pipeline options on both sides; unit recording verification stays
strict; and the binder is verified before it is sealed. A test confirms the
near-leaf completeness check's primary-row rule ignores distinctions made by
the exact pass, which apply time still keeps apart. The remaining
findings are recorded as deliberate differences in the parity table: call
caps, the near-leaf retry, Office file canonicalization, the work-copy PDF
path, cross-process concurrency checks, CLI version and billing checks,
summary concurrency, and the identical Codex diagnostics, page labels, and
exhausted-repair handling. The reviewers then re-checked the fixes and raised
two follow-ups, both resolved: the binder's Markdown leftover rule now accepts
characters the formatter keeps, and a changed summary document now stops the
call like a changed PDF. A final parity re-check found that every reviewed
behavior maps to a reproduced row or a deliberately different row in the
parity table; its corrections cover rate-limit detection, per-page binder
code-span headings, refused qualifier page checks, the final rate-limit wait,
and the dispatch guard, checker, and summary-order rows.

Private engine parity check: Pending for the owner.
