# Task 08 - Simple dashboard

Status: Complete. Implemented and independently reviewed. Synthetic acceptance passed.

## Goal

A finance user who is not a developer can run the dashboard without help.
They upload one CSV with all its files, choose models in plain terms, press
Start and get results. Large batches on a subscription run in rounds so they
stay within the plan's usage limits. Every screen uses plain English. Batches
and summaries can be deleted. Change no prompt, model default, threshold or
interpretation.

## Changes

1. **One upload.** The new batch page takes the CSV and every file together,
   by multi-select, a dropped folder or one `.zip`. The CSV is found by its
   type, and files are matched to the CSV by file name, so folders are
   ignored. The batch name is optional and defaults to the CSV name and the
   date. An `.html` or `.htm` file named in the PDF column, or uploaded with
   the same name as a row's Markdown file, is rendered once to PDF at upload
   with the engine's print-to-PDF function and frozen as that row's paired
   PDF. An HTML file that is a row's only file is rendered the same way and
   processed as a PDF source. Each rendering is recorded in the batch's
   intake. Validation messages name the row and say what to do.
2. **Running.** "Documents processed at the same time" (default 3) replaces
   workers. The batch service takes a round size: start and resume process
   the next round of units, at most that many documents, in manifest order,
   then stop as interrupted with "Paused between rounds: round N of M
   finished". Reconciliation and export run once, after the last round. The
   terminal command takes `--documents-per-round N`. On the review screen,
   rounds are on by default (36 documents) when any model family uses a
   subscription, and off for API-only plans. The overview shows "Round 1 of
   3 finished" and a Continue button. The safety cap on model requests is
   computed from the plan and shown only under Advanced. One "Review and
   start" screen lists the documents, models, access and rounds; Start
   writes the authorization for the exact plan and starts it.
3. **Models.** The per-step table always shows, filled with Recommended
   settings. Recommended settings, All Claude and All GPT change the table in
   the page and work in any order. GPT steps have a model list in both access
   modes; API mode adds "Other (type a model name)". Each step has a plain
   name and an info tip. Access choices sit inline, one row per model family
   in use.
4. **Summaries.** IDs are generated. The form offers Document summaries,
   Document and firm summaries, or both plus a Word report, the optional
   report title, documents processed at the same time and, under Advanced,
   the safety cap. Start plans, authorizes and starts the summary.
5. **Delete.** A batch with its summaries, or one summary, can be deleted
   after a confirmation that lists what is removed. Delete is refused while
   the batch or summary runs. It removes only that batch's or summary's
   folders in the data directory and its registry entry.
6. **Clickable rows.** Rows of batches, summaries, outputs, results and
   failures open their item from anywhere in the row, by mouse or keyboard.
7. **Home.** New batch, recent batches and summaries, a setup check of model
   access, and four steps on how it works.
8. **Wording.** Pages use the terms below. Job IDs, plan hashes, plan times,
   worker counts and call-limit figures appear only in Technical details at
   the bottom of a batch's overview; the call limit is also editable under
   Advanced.

| Plain term | Replaces |
| --- | --- |
| Document, document group | unit, companion group |
| Ready to start | plan frozen, awaiting approval |
| Review and start, Start | build plan, approve |
| Documents processed at the same time | workers |
| Safety cap on model requests | call limit, proposed call limit |
| Round | (new) |
| Recommended settings | production profile |
| Document summaries, firm summaries | source digests, firm pages |
| Word report | binder |
| Summary | summary run, summary ID |
| Technical details | job ID, plan hash |

## Tests

1. `tests/unit/test_app_upload.py`: one upload of a CSV and its files,
   including an HTML companion rendered to PDF, and a `.zip` variant, plans
   with a generated name.
2. `tests/unit/test_batch_rounds.py`: a subscription batch in rounds pauses
   after round 1, continues to the end and reconciles once.
3. `tests/unit/test_app_delete.py`: delete removes a finished batch and its
   summaries from disk and the registry, and is refused while it runs.
4. `tests/unit/test_app_models_table.py`: Recommended settings, All GPT and
   All Claude switch back and forth, and GPT rows offer a model list.

Final checks: one full run of
`.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/unit`,
`.venv/bin/python -B scripts/check_installed_package.py`, and one render
check of each changed page.

## Outcomes

- **Built.** Every change above. The batch service gained `round_size` on
  `start` and `resume`, with `unit_rounds` and the `ROUND_PAUSED` message,
  and accepts a PDF as a row's `local_file`, read as a PDF source. Unit
  verification expects such a source's PDF hash to be the file's own. The
  dashboard's job ID, plan hash, settings-locked time, worker count and call
  numbers moved to Technical details on the overview. Summary IDs are
  generated as `summary-N` and are not shown.
- **Tests.** The four focused tests pass. The single full run of
  `.venv/bin/python -B -m pytest -q -p no:cacheprovider tests/unit` had
  1,597 passed and 661 subtests passed, with no failures. It ran before the
  review fix below, after which only the upload test was run again, and
  passed. `.venv/bin/python -B scripts/check_installed_package.py`
  passed (9 CLI help entry points, 396 leaves, 17 asset constants, 67
  provenance inputs, no deferred modules). Both ran with the package source
  of this change first on the path; the installed-package check is to be
  repeated after merge.
- **Render check.** One pass in Chromium over synthetic batches in every
  state loaded home, new batch, the check page, group notes, Review and
  start, running, paused, safety cap reached, finished, results with the
  evidence panel, failures, a document, outputs, the summary form, a done
  and a ready summary, the not-found page and home after a delete. It
  uploaded CSV, Markdown and HTML files and rendered two HTML pages to PDF
  with Playwright, used the three model buttons, a family change, GPT by API
  with Other, the rounds checkbox, Advanced, clickable rows by mouse and by
  keyboard, and the delete dialog. No visible page text used the replaced
  terms, and the only console error was the deliberate not-found response.
  The check found invisible text on the delete buttons, which was fixed and
  checked again.
- **Review.** Independent review for critical issues found one: a batch with
  a PDF-only row failed unit verification after its model calls, because the
  engine records the PDF itself as the document's PDF. Verification now
  expects that hash, and the upload test runs an HTML-only row through to
  published results. The review found no data loss in delete, no workflow,
  provider or upload security defect, and no handoff-rule breach; one
  docstring example was made generic.
- **Engine hashes.** `batch.py`, `batch_cli.py`, `batch_plan.py` and
  `batch_units.py` changed, so plans frozen before this change cannot start
  or resume after it. Finished batches still show their results and can be
  summarized. The private engine parity check was not run; PDF-only rows
  newly drive the engine's PDF source path in the batch service.

Not done, with reasons:

- HTML pages are rendered during the upload request, one at a time, so a
  large upload with many HTML files takes a while before the check page
  shows.
- An HTML page that loads images from its web address can fetch them while
  rendering, as the engine's print-to-PDF function allows images, styles and
  fonts.
- Rounds are counted in documents in manifest order and are fixed by the
  round size chosen at Start; the round size cannot be changed between
  rounds in the dashboard.
