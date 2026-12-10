# Markets Recon V1 development rules

Read [PRODUCT_PLAN.md](PRODUCT_PLAN.md), [STATE.md](STATE.md), and the active
task brief in that order. Follow the task's scope and acceptance checks.
[README.md](README.md) documents the currently available commands.

## Product contracts

- Keep the 396-leaf taxonomy locked. Preserve deterministic confidence,
  evidence validation, separate Markdown and PDF provenance, selective PDF
  reading, checker verdicts, and explicit failures.
- Reconciliation owns the final machine result and its review status. Keep
  one result per normalized firm and leaf. Preserve contributing evidence,
  lineage, unresolved judgments, and the deterministic exact-leaf rule.
  Exports and summaries consume validated authoritative results.
- Put processing and recovery rules in the shared batch service. The terminal
  command and app worker use that service. Keep job state, usage, and recovery
  above the model transport. Record unknown usage as unknown.
- Keep prompt, model, threshold, and interpretation changes separate from
  structural work. The seed's current prompt and model defaults apply until a
  reviewed task changes them.

## Data, model calls, and Git

- Keep client inputs, credentials, run outputs, recorded model responses,
  private regression fixtures, and historical operator tooling outside Git.
  The historical POC remains a read-only reference.
- Use synthetic text and injected fake runners for tests. Live model calls
  require separate explicit owner authorization recorded for that run. Freeze
  its inputs and configuration, preview the plan, enforce approved run limits
  on dispatch and resume, and keep every attempt.
- Work on a task branch. Commit only the task's files. Push, publish, and
  create pull requests when the owner has authorized the action. Commit
  messages describe the changes and checks.

## Agent workflow

Use the active brief as the implementation prompt. Read the referenced engine
functions and contract before editing. Implement the change, run its exact
checks from the repo root with the project venv, and resolve failures.
Get an independent review for substantive changes. Give each reviewer the
task brief, base, current diff, and test results. Record the completed evidence
in the brief and keep [STATE.md](STATE.md) current.
