# Task 06 - Dashboard

Status: Complete. Implemented and independently reviewed. Synthetic acceptance passed.

## Goal

Give the single operator a small self-hosted web app over the existing batch
and summary services. Without the terminal, the operator can create a batch,
approve and run it, watch progress, stop and resume it, review results with
their evidence, see failures, run summaries, and download every output. The
pages use one calm, data-dense visual style with fixed wording for states,
labels, and errors, and show only values that V1 records or derives. Change
no prompt, model default, threshold, or interpretation.

## Scope

- Pages for the whole workflow: batches home; new batch with upload,
  validation, outputs, model access, and group notes; the batch overview in
  each state (awaiting approval, running, interrupted, failed, finished) with
  the approval and stop dialogs; results with the evidence panel; failures;
  outputs; summary plans, approval, and runs. Busy and blocked states appear
  as banners on those pages.
- An app layer over `marketsrecon.batch`: upload storage, a validation report
  before planning, plan, approval from the confirmed hash and limit, group
  notes preview and resolve, background start, stop, and resume, per-unit
  progress, calls used and remaining, a results query with the evidence join,
  page and file serving limited to frozen inputs, a failures view, summary
  plans and runs, downloads, and typed errors for busy, exclusion, older-plan,
  and stale states.
- Analyst review stays in the exported spreadsheet. Results are read-only.

## Decisions

- **Package.** The app is the `marketsrecon.app` subpackage. The engine's
  implementation hashes cover only top-level package modules, prompts, and
  the taxonomy, so dashboard changes do not alter frozen plans.
- **Stack.** FastAPI with Jinja2 server-rendered templates, plain CSS built
  from shared colour, type, and spacing tokens, and a little vanilla
  JavaScript for dialogs and progress polling. No build step, CDN, or external font at runtime, so
  the app works offline. New dependencies are pinned.
- **Start.** `python -m marketsrecon.app --data-dir DIR [--host 127.0.0.1]
  [--port 8000]`. It binds to localhost by default and has no login. The data
  directory must be outside the checkout. It holds uploads, job directories,
  approvals, background run records, and a JSON batch registry. There is no
  database.
- **Background work.** Start, resume, grouping resolution, and summary runs
  run in a separate process, in its own session, that calls the batch service.
  Stop sends that process group an interrupt, as Ctrl-C does in a terminal,
  and the service records the batch as interrupted. Displayed state always
  comes from the service's own status, so restarting the app loses nothing.
- **Request safety.** Every form carries a per-installation token, and
  requests must name an allowed host, so another website cannot drive the app.
- **Files.** Uploaded files are stored where the source CSV's relative paths
  resolve and become read-only once a plan is frozen. Pages and documents are
  served only by source ID from the frozen plan's manifest, with PDF pages
  rendered through `page_render.py`. Downloads come only from verified
  service outputs.

## Tests

The dashboard tests in `tests/unit/test_app_*.py` use synthetic data. The four
workflow tests use the FastAPI test client and fake runners with no network.

1. Upload a small batch, validate, plan, approve, start, poll status to
   finished, list results, open one result's evidence, and download the
   spreadsheets.
2. Stop a running batch, then resume it to finished.
3. Page and file serving refuses paths outside the job's frozen inputs.
4. Run summaries through to a binder download.
5. Check that only verified physical pages get PDF links and that an
   unverified Markdown citation opens the source document.

Final checks: one full run of
`.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/unit`,
`.venv/bin/python -B scripts/check_installed_package.py`, and one render
check of each page.

## Outcomes

- **Built.** `python -m marketsrecon.app` serves the home list, new batch
  with upload, validation report, outputs, model access, and group notes,
  the overview in every state with approval, stop, and resume, results with
  filters, search, sorting, paging, and the evidence panel, failures, the
  frozen document and PDF page views, outputs and downloads, and summary
  plans, approval, runs, and downloads. The engine and batch service are
  unchanged.
- **Tests.** The four focused tests pass:
  `tests/unit/test_app_workflow.py`, `test_app_resume.py`,
  `test_app_file_serving.py`, and `test_app_summaries.py`. The full unit
  run passed 1,587 tests and 661 subtests, and the installed-package check
  passed with the app entry point. A one-time render check loaded 23 page
  states with real synthetic batch data in Chromium. Every page returned
  200 with no console or content-policy errors.
- **Review.** The independent review found no security, data-loss, or
  escaping defect. It found two issues, both fixed. A pid reused after a
  crash could make a dead background run look live, which blocked resume
  and could signal an unrelated process. Each worker now holds a lock in its
  run folder for its lifetime, and the app treats a run it did not start as
  live only while that lock is held. Comments also cited documents outside
  the repository; they now state the behavior directly.
- **Owner follow-up.**
  - The overview shows run time per start or resume run, for example
    "Run time 5 h 03 min over 2 runs (09:12–11:04, 1 h 52 min; resumed
    11:20–14:31, 3 h 11 min)". A batch run from the terminal, with no app
    run records, shows the time its attempts cover.
  - Uploaded group notes can be removed before the plan is frozen. The
    service keeps a previewed grouping request in the draft's job directory
    and refuses a plan without notes while one exists, so the notes and that
    directory move together, under the job's own lock, to `discarded/<time>/`
    in the batch folder. Nothing is deleted, and a grouping call already made
    stays recorded there. The next plan starts a new job. Independent review
    of this change found no critical issue.
  - Pages show calls used against the approved limit and no longer show
    calls remaining.
  - The stop-and-resume test also checks the per-run time line.
- **Navigation fixes.** Only whole-page matches, column matches and direct
  PDF reads link to physical pages. The summary form now uses
  `GET /batches/{bid}/summaries`, leaving `new` available as a summary ID.
  Both focused tests passed, including approval and binder download for
  a summary named `new`.
- **Not implemented, with reasons.**
  - The summary plan form has no binder formatting choice. The Word binder
    (`.docx`) turns firm-page Markdown lists, subheadings, and code spans
    into Word formatting by default, and the frozen plan shows the value.
  - While a batch runs or is interrupted, a failed document's reason reads
    "Document failed" without its message. The message comes from the
    results file once it is published.
  - A failed ingest says "Fix the file and include it in a new batch.",
    because the recorded failure does not say whether the Markdown or the
    PDF was unreadable. A review reason without display text shows its code.
  - The evidence panel opens with a page load rather than in place. Sort
    headers and paging are links.
  - The outputs page does not split the failures export into document
    failures and dropped evidence. Summary runs are listed on the outputs
    page rather than on a page of their own. Summaries planned with the
    terminal command are listed read-only, because summary pages need the
    app's record of the plan.
  - Companion group counts appear in the companion groups panel and the
    validation summary, not as warning rows.
  - On the home list, a batch that is busy keeps its last known status only
    while the app keeps running.
  - A batch without a plan shows a neutral "Draft" status with "Plan not
    built".
  - Pages do not total the token usage and cost that API-mode call records
    hold when the provider reports them. No time estimates or typical-usage
    figures are shown, because V1 does not record them.
