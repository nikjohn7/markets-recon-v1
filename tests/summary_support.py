"""Synthetic completed batches for summary-run tests.

Every firm, title, URL and sentence here is invented. `complete_batch` writes
Markdown sources under the test's temporary directory, plans the batch,
authorizes it with its proposed limit and runs it through `marketsrecon.batch`
with `ExtractionRunner`, a fake transport that answers analyze and checker
prompts. Extend `SyntheticSource` and `ExtractionRunner` for more cases.
"""
from __future__ import annotations

import csv
import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from marketsrecon import batch, ingest
from marketsrecon.batch_plan import BatchPlan


@dataclass(frozen=True)
class SyntheticSource:
    """One synthetic Markdown note with at most one explicit allocation call."""

    number: int
    firm: str
    leaf: str = "US Large Cap"
    view: str | None = "O"

    @property
    def title(self) -> str:
        return f"Research note {self.number:03}"

    @property
    def source_id(self) -> str:
        return ingest.slugify(f"{self.firm} {self.title}")

    @property
    def url(self) -> str:
        return f"https://example.test/note/{self.number}"

    @property
    def quote(self) -> str:
        stance = {"O": "overweight", "U": "underweight"}[self.view]
        size = {"US Large Cap": "large", "US Small Cap": "small"}[self.leaf]
        return f"We are {stance} US {size}-cap equities in illustrative portfolio {self.number:03}."


DEFAULT_SOURCES = (
    SyntheticSource(1, "Example Alpha Partners"),
    SyntheticSource(2, "Example Alpha Partners", leaf="US Small Cap", view="U"),
    SyntheticSource(3, "Example Beta Advisers"),
)


def write_sources(root: Path, sources: tuple[SyntheticSource, ...]) -> Path:
    """Write the notes and their source CSV under `root` and return the CSV path."""
    (root / "markdown").mkdir(parents=True)
    manifest = root / "sources.csv"
    with manifest.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(("firm", "source", "url", "local_file"))
        for source in sources:
            path = root / "markdown" / f"note-{source.number:03}.md"
            body = source.quote if source.view else "This note lists the sections of the report."
            path.write_text(f"\n\n{body}\n", encoding="utf-8")
            writer.writerow((source.firm, source.title, source.url, path.relative_to(root)))
    return manifest


class ExtractionRunner:
    """Fake model transport for batch extraction: analyze and checker prompts only."""

    def __init__(self, sources: tuple[SyntheticSource, ...]):
        self.sources = {source.source_id: source for source in sources}
        self.calls: list[tuple[str, str]] = []

    def __call__(self, command, prompt):
        inputs = json.loads(prompt.rsplit("## Machine-readable inputs\n", 1)[1])
        source = self.sources[inputs["source_id"]]
        if "chunk_id" in inputs:
            self.calls.append(("analyze", source.source_id))
            candidates = []
            if source.view is not None:
                candidates.append({
                    "source_id": source.source_id, "chunk_id": inputs["chunk_id"], "view": source.view,
                    "sub_asset_raw": source.leaf, "sub_asset_class": source.leaf,
                    "taxonomy_match": "exact", "call_language": "explicit_stance", "evidence_kind": "prose",
                    "evidence_quote": source.quote, "locator": inputs["chunk_id"],
                    "reasoning": "The report states its relative allocation.",
                })
            payload = {"summary": "Synthetic portfolio update", "candidates": candidates}
        else:
            self.calls.append(("check", source.source_id))
            [candidate] = inputs["candidates"]
            payload = {"verdicts": [{
                "index": candidate["index"], "supports_view": "pass", "forward_looking": "pass",
                "asset_match": "pass", "evidence_strength": "decisive",
            }]}
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")


@dataclass(frozen=True)
class CompletedBatch:
    """A batch processed to completion, with the inputs that produced it."""

    job_dir: Path
    plan: BatchPlan
    status: batch.BatchStatus
    sources: tuple[SyntheticSource, ...]
    runner: ExtractionRunner = field(repr=False)


def complete_batch(
    tmp_path: Path, sources: tuple[SyntheticSource, ...] = DEFAULT_SOURCES, *, name: str = "job",
    outputs: tuple[str, ...] = ("reconcile",),
) -> CompletedBatch:
    """Plan, authorize and run a synthetic batch to completion with fake extraction."""
    manifest = write_sources(tmp_path / f"{name}-inputs", sources)
    job_dir = tmp_path / name
    runner = ExtractionRunner(sources)
    frozen = batch.plan(manifest, job_dir, outputs=outputs)
    authorization = batch.BatchAuthorization(frozen.job_id, frozen.sha256, frozen.proposed_call_limit)
    status = batch.start(job_dir, authorization, runner=runner)
    assert status.state.outputs_ready, status.state
    return CompletedBatch(job_dir, frozen, status, sources, runner)
