# Markets Recon V1 - State

_Last updated: 2026-12-10_

## Current State

V1 starts from the reviewed Python 3.11 engine with its 396-leaf taxonomy,
16 model prompts, and portable tests. The engine ingests and checks sources,
reconciles final machine results, and produces spreadsheet and Word outputs.
The existing terminal commands run these stages individually. The app and
the operator command will share a persisted batch service.

## Recent Changes

- 2026-12-10: Defined the client handoff history audit, documented scans for staged changes and commit messages, and used external job paths in the export examples.
- 2026-12-10: Specified per-group batch recovery, separately authorized group-note resolution, frozen dispatch settings, and receipt checks before binding.
- 2026-12-10: Seeded the reviewed engine and added the app plan, shared agent guidance, and first implementation brief.

## Next / Open

Start [Task 01, Shared resumable batch runner](tasks/01-resumable-batch-runner.md).
[Task 02, Batch summaries and binder](tasks/02-batch-summaries.md) follows,
then the app worker, production model adapter, and dashboard. Provider,
deployment, and analyst workflow decisions remain open in the
[product plan](PRODUCT_PLAN.md).
