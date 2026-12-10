# Markets Recon V1 - State

_Last updated: 2026-12-10_

## Current State

V1 starts from the reviewed Python 3.11 engine with its 396-leaf taxonomy,
16 model prompts, and portable tests. The engine ingests and checks sources,
reconciles final machine results, and produces spreadsheet and Word outputs.
The existing terminal commands run these stages individually. The app and
the operator command will share a persisted batch service.

## Recent Changes

- 2026-12-10: Added handoff-grade repository rules to AGENTS.md and CLAUDE.md: no machine-specific paths, no references outside this repository, outcome-only private checks, no AI attribution, and a pre-commit leak scan. Revised Task 01 (per-group checkpoints with ungrouped sources as groups of one, manifest-relative paths, plan-bound authorization with a generous call limit, companion groups from a `group` column or frozen group notes) and moved summaries to a new Task 02.
- 2026-12-10: Seeded the reviewed engine and added the app plan, shared agent guidance, and first implementation brief.

## Next / Open

Start [Task 01, Shared resumable batch runner](tasks/01-resumable-batch-runner.md).
[Task 02, Batch summaries and binder](tasks/02-batch-summaries.md) follows,
then the app worker, production model adapter, and dashboard. Provider,
deployment, and analyst workflow decisions remain open in the
[product plan](PRODUCT_PLAN.md).
