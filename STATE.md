# Markets Recon V1 - State

_Last updated: 2026-12-10_

## Current State

V1 uses a Python 3.11 engine with a locked 396-leaf taxonomy. The shared batch
service and operator CLI freeze plans, authorize dispatch, process Markdown
with optional paired PDFs, and resume from verified checkpoints for standalone
sources and companion groups. The service reconciles the whole batch and
publishes validated authoritative results and optional CSV/XLSX exports.
Stage-level engine commands are also available.

## Recent Changes

- 2026-12-10: Specified Task 02 as a separately authorized follow-on summary run over a completed batch, with its own records area so sealed batch checkpoints stay verifiable.
- 2026-12-10: Added the resumable batch service and operator CLI. Verified a 105-source synthetic batch against the standalone engine and checked interruption recovery, authorization, and publication. The private engine parity check passed (24 passed, 0 failed). An interrupt during output parsing now keeps the attempt record and completes its reservation.
- 2026-12-10: Defined the client handoff history audit, documented scans for staged changes and commit messages, and used external job paths in the export examples.
- 2026-12-10: Specified per-group batch recovery, separately authorized group-note resolution, frozen dispatch settings, and receipt checks before binding.
- 2026-12-10: Seeded the reviewed engine and added the app plan, shared agent guidance, and first implementation brief.

## Next / Open

The [shared batch runner](tasks/01-resumable-batch-runner.md) is complete,
including the private engine parity check. The next implementation brief is [Batch summaries and binder](tasks/02-batch-summaries.md), followed by
the app worker, production model adapter, and dashboard. Provider, deployment,
and analyst workflow decisions remain open in the [product plan](PRODUCT_PLAN.md).
