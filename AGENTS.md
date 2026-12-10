# Markets Recon development rules

Read [STATE.md](STATE.md) and [README.md](README.md) before making changes.

- Keep the taxonomy locked at 396 leaves. Scoring comes from the deterministic rubric. Preserve separate Markdown and PDF provenance, exact evidence matching, and explicit checker and failure outcomes.
- Keep final calls and review status in reconciled results. Exports and summaries consume those results. Preserve lineage and evidence when merging.
- Use synthetic unit tests with fake runners. The maintainer runs the mandatory saved-output regression against its read-only private reference. Missing or altered reference material must fail that suite.
- Keep documents, model records, run outputs, credentials, and historical batch tools in private storage outside the handoff. Use relative paths or explicit configuration for portable code.
- Get explicit owner authorization before model calls or live batches. Preserve preview, plan pinning, launch caps, and recorded attempts in internal batch workflows.
- Test the changed entry points and get an independent review for substantive changes. Keep prompt or policy changes in reviewable commits.
