# Markets Recon V1 product plan

## Handoff and workflow

Markets Recon V1 is the application source repository and the engineering
history the client can receive at handover. The dashboard supports document
submission, processing status, read-only evidence review, exports, and
access to earlier batches. In V1, analysts record review decisions in the
exported spreadsheet. The maintainer can start the same batch from a
terminal using a source list. Maintain the engine and shared job service in
this repository.

| Component | Responsibility |
| --- | --- |
| Engine | Ingest documents, extract and check views, reconcile evidence, and produce results |
| Batch service | Validate a plan, schedule processing, record attempts, resume safely, and publish complete outputs |
| App backend and worker | Create batches, perform background work, and expose progress and results |
| Dashboard | Submit documents, show batch progress, review evidence, and download outputs |
| Operator CLI | Start, inspect, and resume a batch through the shared service |

The handoff target is one packaged application with the dashboard, backend,
worker, and engine. Keep deployment credentials and document storage
configurable. The initial packaging target is a single container with mounted
storage and an embedded database such as SQLite for job metadata. Decide the
hosting and ownership arrangement with the client before deployment.

## Inputs and results

Start with Markdown and an optional paired PDF, or a PDF on its own. The
dashboard turns uploaded HTML pages into PDFs. Distinguish an absent optional
PDF from a file reference that fails to resolve. Preserve physical PDF page
provenance and clear source failures. Confirm whether URL ingestion needs app
support at launch.

A batch publishes one validated `<batch>/reconciled/results.json`. It owns the
machine's final calls, confidence, review status, evidence, and lineage. The
portable [results contract](docs/RESULTS_CONTRACT.md) governs consumers.
Spreadsheets are projections of that file. Summaries and binders are selectable
outputs and carry the result version they describe.

Keep the current exact-leaf rule. Matching views merge. For a conflict, a
strictly newest document takes precedence when every row is dated. A remaining
two-row conflict is uncertain. For three or more rows, select the most common
view and treat a tie as uncertain. Count uncertain rows as votes and flag
conflicts for review. Preserve retained passages and an audit of superseded
contributors.

After V1, record analyst decisions as a separate append-only overlay keyed to the batch,
result ID, and result version. Retain the machine result and its evidence.
Changed evidence or view requires reconfirmation. Export the effective
reviewed result and regenerate or withhold summaries after material changes.

## Delivery order

1. [Shared resumable batch runner](tasks/01-resumable-batch-runner.md).
   Prove the complete operator workflow with synthetic data, including
   interrupted runs and explicit source failures, through reconciliation and
   export. The same command can run an owner-authorized live batch using the
   engine settings captured in the frozen plan.
2. [Batch summaries and binder](tasks/02-batch-summaries.md). Add a
   separately authorized follow-on summary run that produces digests, firm
   pages, and the binder from the verified results of a batch that completed
   or partially failed with its outputs ready, without repeating extraction.
3. [Production defaults and model transport](tasks/03-production-defaults.md).
   Make the reviewed production profile the batch service default, with a
   model transport that reads PDF pages as the profile requires and
   model-assisted near-leaf reconciliation under the plan's authorization.
4. [Parallel processing units](tasks/04-parallel-units.md). Process
   independent units of one job, and the items of a summary run, in
   parallel with bounded concurrency. They share their run's authorization,
   call limit, and single-writer state.
5. [Model access](tasks/05-model-access.md). Reach models through either the
   subscription CLIs or a direct API, selectable per model family in each
   frozen plan, reusing the shared page rendering. Check the
   account and billing for the chosen access route, and the CLI version when
   that route is a subscription CLI, before a live run.
6. [Dashboard](tasks/06-dashboard.md). Connect the shared service to the app
   worker and an approved production model adapter, and build the dashboard
   workflow from input through evidence review and export. Prove progress,
   recovery, and evidence handling against an owner-approved control.
   Confirm analyst actions and how analysts group their work before
   completing the review interface.
7. [Model choice per step](tasks/07-model-choice.md). Let the operator choose
   each step's model family and model, with the production profile as the
   default, so a client with one provider can run every step on it.
8. [Simple dashboard](tasks/08-simple-dashboard.md). Let a finance user
   who does not use a terminal upload one CSV with its files, choose models
   in plain terms, start, and run large subscription batches in rounds,
   with plain wording on every screen and delete for batches and summaries.
9. [Model usage and prompt-cache reporting](tasks/09-model-usage.md). Show
   reported consumption by stage, provider and model for each batch and summary.
10. [Optimized model requests](tasks/10-optimized-requests.md). Offer a frozen
    opt-in layout with reusable instructions and verified Markdown delivery.
11. Packaging. Validate a packaged deployment, data access, retention, and
   recovery in the agreed client environment.

Each item's number is its task number. Its brief is added to `tasks/` when
work on it starts.

Provider choice, authentication, hosting, repository ownership, access and
retention, expected workload, and analyst review actions still need owner or
client decisions. Tasks 01 through 03 use the current engine interface with
fake runners for their acceptance checks.

## Maintainer verification

Release work preserves the existing evidence and result contracts. Test new
behavior with synthetic sources. The maintainer also runs a private engine
parity check against earlier saved outputs after work that changes or newly
drives the engine. Its inputs stay outside this repository. Task briefs record
only its command name, date, and pass and fail counts. A missing or changed
input counts as a failure.
