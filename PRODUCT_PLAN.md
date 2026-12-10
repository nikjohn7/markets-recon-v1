# Markets Recon V1 product plan

## Handoff and workflow

Markets Recon V1 is the application source repository and the engineering
history the client can receive at handover. The dashboard supports document
submission, processing status, evidence review, analyst decisions, exports,
and access to earlier batches. The maintainer can start the same batch from a
terminal using a source list. Maintain the engine and shared job service in
this repository.

| Component | Responsibility |
| --- | --- |
| Engine | Ingest documents, extract and check views, reconcile evidence, and produce results |
| Batch service | Validate a plan, schedule processing, record attempts, resume safely, and publish complete outputs |
| App backend and worker | Create batches, perform background work, and expose progress and results |
| Dashboard | Submit documents, show batch progress, review evidence, record decisions, and download outputs |
| Operator CLI | Start, inspect, and resume a batch through the shared service |

The handoff target is one packaged application with the dashboard, backend,
worker, and engine. Keep deployment credentials and document storage
configurable. The initial packaging target is a single container with mounted
storage and an embedded database such as SQLite for job metadata. Decide the
hosting and ownership arrangement with the client before deployment.

## Inputs and results

Start with Markdown and an optional paired PDF. Distinguish an absent optional
PDF from a file reference that fails to resolve. Preserve physical PDF page
provenance and clear source failures. Confirm whether URL ingestion, PDF-only
documents, and companion grouping need app support at launch.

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

Record analyst decisions as a separate append-only overlay keyed to the batch,
result ID, and result version. Retain the machine result and its evidence.
Changed evidence or view requires reconfirmation. Export the effective
reviewed result and regenerate or withhold summaries after material changes.

## Delivery order

1. [Shared resumable batch runner](tasks/01-resumable-batch-runner.md).
   Prove the complete operator workflow with synthetic data, including
   interrupted runs and explicit source failures.
2. Connect the shared service to the app worker and an approved production
   model adapter. Prove progress, recovery, and evidence handling against an
   owner-approved control.
3. Build the dashboard workflow from input through evidence review and export.
   Confirm analyst actions and how analysts group their work before completing
   the review interface.
4. Validate a packaged deployment, data access, retention, and recovery in the
   agreed client environment.

Provider choice, authentication, hosting, repository ownership, access and
retention, expected workload, and analyst review actions still need owner or
client decisions. Task 01 uses the current engine interface with fake runners
for its acceptance checks.

## Maintainer verification

The initial tree was seeded from reviewed engine snapshot `3999168`, including
all runtime prompts, the taxonomy, schema, and portable tests. Release work
preserves the existing evidence and result contracts. Test new behavior with
synthetic sources, and run the original saved-output qv3 checks for engine
and batch work.

Set `V1_ROOT` to the V1 checkout, `LEGACY_ROOT` to the maintainer's original
development checkout, and `MR_POC_ROOT` to the unchanged POC reference. Run the
maintainer suite from that development checkout so it can read its original
harness and fixture manifest while importing the V1 engine.

```sh
(
  cd "$LEGACY_ROOT" &&
  PYTHONPATH="$V1_ROOT/src" MR_POC_ROOT="$MR_POC_ROOT" \
    "$V1_ROOT/.venv/bin/python" -B -m pytest -q -p no:cacheprovider tests/regression
)
```

The private suite fails visibly on missing or changed inputs. It verifies
bounded saved-output compatibility. Synthetic engineering tests and approved
live quality controls cover their own acceptance cases. Keep the originals,
run plans, and recordings in the maintainer archive.
