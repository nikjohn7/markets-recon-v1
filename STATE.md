# Markets Recon

_Last updated: 2026-12-10_

## Current State

The Python engine ingests source documents, checks allocation calls against
their evidence, and produces authoritative results with one row per normalized
firm and taxonomy leaf. Exports and summaries consume these results. The
reconciliation rule merges matching views and flags conflicting views for
review. The engine supports offline spreadsheet export and Word binding from
saved inputs. Production model service integration and the analyst dashboard
are future work.

## Recent Changes

- 2026-12-10: Prepared the source handoff with the current reconciliation rule, staged-file digest prompt, and Word binder formatting fixes.
