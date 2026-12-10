# Markets Recon V1 development rules

Read [PRODUCT_PLAN.md](PRODUCT_PLAN.md), [STATE.md](STATE.md), and the active
task brief in that order. Follow the task's scope and acceptance checks.
[README.md](README.md) documents the currently available commands.

## Handoff-grade repository

The client receives the application source and its reviewed Git history.
Every tracked file, commit message, branch name, tag, and pull request must
be fit for the client to read. Apply these rules to every change, including
drafts, tests, and comments.

- **Self-contained.** The repository must make sense on its own. Reference only
  files in this repository, public documentation, or a named environment
  variable or placeholder that the reader sets (for example `$JOB_DIR`).
- **No machine-specific details.** Do not commit absolute paths, home
  directories, usernames, hostnames, local mount points, editor or tool
  configuration, or output copied from a local shell that contains them. Write
  paths relative to the repository root or as placeholders. Tests build paths
  from `tmp_path` or use plainly synthetic values.
- **No references to work outside this repository.** Do not mention earlier
  repositories, prototypes, private archives, earlier task numbers, earlier
  commits, private run IDs, batch names, or internal decision logs. State the
  behavior and its reason directly. Numbered task references must point to a
  brief in `tasks/`.
- **No client or private data.** Client documents, excerpts, source lists,
  run outputs, recorded model responses, credentials, and private regression
  fixtures stay outside Git. Synthetic test text must not quote client material.
- **Reviewed content only.** Do not copy code, prompts, documents, or fixtures
  from another repository unless a task brief authorizes and reviews it.
- **Private checks report outcomes only.** Record a maintainer check that
  depends on private material in its task brief by command name, date, and
  pass and fail counts. Its paths, fixture names, and contents stay outside
  the repository.
- **No AI attribution.** Omit AI co-author trailers and credit to AI tools in
  commits, pull requests, comments, and files.
- **History is permanent.** Check each commit before it is pushed and preserve
  published history. Before client handoff, audit all refs the client will
  receive and every reachable commit, including commits that predate these
  rules. If published history fails the audit, prepare a separate delivery
  repository with corrected history and audit it before handoff.

Before every commit, set `COMMIT_MESSAGE_FILE` to the file containing the
proposed message. Scan the staged additions and the message, then fix every
genuine hit. The scan rules, synthetic test values, and references to an
existing brief in `tasks/` can produce expected matches. Review both the diff
and the message for any policy violations the patterns miss.

```sh
handoff_paths='(^|[^[:alnum:]_./$~}-])(/(Users|home|root|tmp|private|var|mnt|media|Volumes|run/(media|user)|workspaces?|opt|srv|etc)(/|[^[:alnum:]_.-]|$)|[[:alpha:]]:[/\\]|~[[:alnum:]_.-]*/|\\\\)|file://'
handoff_refs='(^|[^[:alnum:]_])task[[:space:]]*[0-9]+([^[:alnum:]_]|$)|client[[:space:]]+decision[[:space:]]+[0-9]+'
handoff_credit='co-authored-by:|generated[[:space:]]+(with|by|using)([[:space:]]|$)|AI[-[:space:]](assisted|generated)'
handoff_tools='ChatGPT|Claude|Codex|Copilot|Cursor|Gemini|OpenAI|Anthropic'
handoff_tool_credit="((written|authored|built|made|created|assisted|powered)[[:space:]]+(with|by|using)|authors?[[:space:]]*:).*($handoff_tools)"
handoff_pattern="$handoff_paths|$handoff_refs|$handoff_credit|$handoff_tool_credit"

git diff --cached --no-color --no-ext-diff -U0 | sed -n 's/^+//p' | grep -inE "$handoff_pattern"
grep -inE "$handoff_pattern" < "$COMMIT_MESSAGE_FILE"
```

Private maintainer notes may live in a gitignored `*.local` file in the
checkout.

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
  structural work. The current prompt and model defaults apply until a
  reviewed task changes them.

## Data, model calls, and Git

- Use synthetic text and injected fake runners for tests. Live model calls
  require separate explicit owner authorization recorded for that run. Freeze
  its inputs and configuration, preview the plan, enforce approved run limits
  on dispatch and resume, and keep every attempt.
- Keep job directories, model records, and deliverables outside the checkout.
  Set their locations with command options or environment variables.
- Work on a task branch. Commit only the task's files. Push, publish, and
  create pull requests only when the owner has authorized the action.
- Commit messages describe the change and the checks run, in the repository's
  own terms. Task briefs in `tasks/` are the only task numbering.

## Agent workflow

Use the active brief as the implementation prompt. Read the referenced engine
functions and contract before editing. Implement the change, run its exact
checks from the repo root with the project venv, and resolve failures.
Get an independent review for substantive changes. Give each reviewer the
task brief, base, current diff, and test results, and ask them to apply the
handoff rules above. Record the completed evidence in the brief and keep
[STATE.md](STATE.md) current.
