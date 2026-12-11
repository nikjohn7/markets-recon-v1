"""Synthetic completed batches and fake summary transport for summary-run tests.

Every firm, title, URL and sentence here is invented. `complete_batch` writes
Markdown sources under the test's temporary directory, plans the batch,
authorizes it with its proposed limit and runs it through `marketsrecon.batch`
with `ExtractionRunner`, a fake transport that answers analyze and checker
prompts. `SummaryRunner` answers digest and firm-page prompts only and fails
the test on any other prompt, so a summary test can prove it made no
extraction or reconciliation call.
"""
from __future__ import annotations

import csv
import hashlib
import json
import re
import subprocess
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from marketsrecon import batch, ingest, summarize
from marketsrecon.batch_plan import BatchPlan
from marketsrecon.summary_dispatch import SummaryAuthorization
from marketsrecon.summary_plan import SummaryPlan


@dataclass(frozen=True)
class SyntheticSource:
    """One synthetic Markdown note with at most one explicit allocation call.

    `view=None` gives a valid note without allocation calls. `group` places the
    note in a companion group through the source CSV's `group` column.
    `invalid` writes undecodable bytes, so the batch fails that source
    explicitly at ingest.
    """

    number: int
    firm: str
    leaf: str = "US Large Cap"
    view: str | None = "O"
    group: str = ""
    invalid: bool = False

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

# Three invented firms. Gamma has two separate notes with opposite views on
# the same leaf. Delta's two notes form one companion group. Epsilon has a
# valid note without allocation calls and an undecodable note.
RICH_SOURCES = (
    SyntheticSource(11, "Example Gamma Capital"),
    SyntheticSource(12, "Example Gamma Capital", view="U"),
    SyntheticSource(13, "Example Delta Research", group="delta-pair"),
    SyntheticSource(14, "Example Delta Research", leaf="US Small Cap", view="U", group="delta-pair"),
    SyntheticSource(15, "Example Epsilon Partners", view=None),
    SyntheticSource(16, "Example Epsilon Partners", invalid=True),
)
RICH_CONFLICT_IDS = (RICH_SOURCES[0].source_id, RICH_SOURCES[1].source_id)
RICH_COMPANION_IDS = (RICH_SOURCES[2].source_id, RICH_SOURCES[3].source_id)
RICH_NO_CALL_ID = RICH_SOURCES[4].source_id
RICH_FAILED_IDS = (RICH_SOURCES[5].source_id,)
RICH_INCLUDED_IDS = tuple(source.source_id for source in RICH_SOURCES if not source.invalid)
# Expected firm pages as (display firm, page name), in summary plan order.
RICH_FIRMS = (
    ("Example Delta Research", "example-delta-research"),
    ("Example Epsilon Partners", "example-epsilon-partners"),
    ("Example Gamma Capital", "example-gamma-capital"),
)


def write_sources(root: Path, sources: tuple[SyntheticSource, ...]) -> Path:
    """Write the notes and their source CSV under `root` and return the CSV path."""
    (root / "markdown").mkdir(parents=True)
    manifest = root / "sources.csv"
    grouped = any(source.group for source in sources)
    columns = ("firm", "source", "url", "local_file")
    with manifest.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow((*columns, "group") if grouped else columns)
        for source in sources:
            path = root / "markdown" / f"note-{source.number:03}.md"
            if source.invalid:
                path.write_bytes(b"\xff")
            else:
                body = source.quote if source.view else "This note lists the sections of the report."
                path.write_text(f"\n\n{body}\n", encoding="utf-8")
            row = (source.firm, source.title, source.url, path.relative_to(root))
            writer.writerow((*row, source.group) if grouped else row)
    return manifest


class ExtractionRunner:
    """Fake model transport for batch extraction: analyze and checker prompts only.

    Companion prompts are answered like any other analyze prompt; the
    companion sources they name are recorded in `companion_reads`.
    """

    def __init__(self, sources: tuple[SyntheticSource, ...]):
        self.sources = {source.source_id: source for source in sources}
        self.calls: list[tuple[str, str]] = []
        self.companion_reads: list[str] = []

    def __call__(self, command, prompt):
        inputs = json.loads(prompt.rsplit("## Machine-readable inputs\n", 1)[1])
        if "clusters" in inputs:
            # Batch reconciliation's near-leaf judgment keeps every row a distinct call.
            self.calls.append(("near_leaf", ""))
            payload = {"clusters": [{
                "cluster_id": cluster["cluster_id"],
                "groups": [{"member_row_ids": [row["row_id"]], "relationship": "distinct",
                            "canonical_leaf": None, "primary_row_id": None,
                            "reason": "The notes state separate allocations."} for row in cluster["rows"]],
            } for cluster in inputs["clusters"]]}
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")
        source = self.sources[inputs["source_id"]]
        assert not source.invalid, f"undecodable source reached the model: {source.source_id}"
        if "chunk_id" in inputs:
            self.calls.append(("analyze", source.source_id))
            if "## Companion document already analyzed in this grouped source set" in prompt:
                self.companion_reads.append(source.source_id)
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

    @property
    def included_source_ids(self) -> tuple[str, ...]:
        """Source IDs with a document in the results, in manifest order."""
        return tuple(source.source_id for source in self.sources if not source.invalid)

    @property
    def failed_source_ids(self) -> tuple[str, ...]:
        """Source IDs the batch failed explicitly, in manifest order."""
        return tuple(source.source_id for source in self.sources if source.invalid)

    @property
    def companion_groups(self) -> dict[str, tuple[str, ...]]:
        """Companion group label to its member source IDs, in manifest order."""
        groups: dict[str, tuple[str, ...]] = {}
        for source in self.sources:
            if source.group:
                groups[source.group] = (*groups.get(source.group, ()), source.source_id)
        return groups

    @property
    def expected_firms(self) -> tuple[tuple[str, str], ...]:
        """Firms with an included source as (display firm, page name), sorted by page name."""
        firms = {source.firm for source in self.sources if not source.invalid}
        return tuple(sorted(((firm, ingest.slugify(firm)) for firm in firms), key=lambda item: item[1]))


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
    status = batch.start(job_dir, authorization, runner=runner, workers=1)
    assert status.state.outputs_ready, status.state
    return CompletedBatch(job_dir, frozen, status, sources, runner)


# --------------------------------------------------------------------------- #
# Fake summary transport
# --------------------------------------------------------------------------- #

_REPAIR = re.compile(
    r"The previous response did not satisfy the (?:JSON|Markdown) contract\. "
    r"Return only corrected (?:JSON|Markdown)\.\n\n"
)
_THEMES = (
    ("Rate path", "The note expects policy rates to drift lower over the year.",
     ["Illustrative rate cuts are spread across two quarters."]),
    ("Earnings breadth", "The note sees profit growth widening beyond a few sectors.",
     ["Illustrative margins hold steady in the base case."]),
)


def _heading(prompt_file: Path) -> str:
    return prompt_file.read_text(encoding="utf-8").split("\n", 1)[0]


def _prompt_inputs(prompt: str) -> dict:
    """Return the machine-readable inputs of a first prompt or a repair prompt."""
    marker = "## Machine-readable inputs\n"
    if marker in prompt:
        return json.loads(prompt.rsplit(marker, 1)[1])
    parts = _REPAIR.split(prompt)
    if len(parts) < 2:
        pytest.fail("summary prompt carries no machine-readable inputs")
    return json.loads(parts[-1])["original_inputs"]


class SummaryRunner:
    """Fake model transport for digest and firm-page calls; any other prompt fails the test.

    `calls` holds `("digest", source_id)` and `("firm_page", firm)` for every
    call, repairs included. The first call matching `interrupt_at` raises
    `KeyboardInterrupt` after it is recorded. Each call in `malformed` gets an
    invalid first answer, so the engine repairs it. `on_call(kind, key)` runs
    before each answer.
    """

    def __init__(
        self, *, interrupt_at: tuple[str, str] | None = None,
        malformed: frozenset[tuple[str, str]] | set[tuple[str, str]] = frozenset(),
        on_call: Callable[[str, str], None] | None = None,
    ):
        self.interrupt_at = interrupt_at
        self.malformed = frozenset(malformed)
        self.on_call = on_call
        self.calls: list[tuple[str, str]] = []
        self._interrupted = False
        self._malformed_sent: set[tuple[str, str]] = set()
        self._digest_heading = _heading(summarize.DIGEST_PROMPT)
        self._firm_page_heading = _heading(summarize.FIRM_PAGE_PROMPT)

    def __call__(self, command, prompt):
        if prompt.startswith(self._digest_heading + "\n"):
            inputs = _prompt_inputs(prompt)
            call = ("digest", inputs["source_id"])
            answer = self._digest
        elif prompt.startswith(self._firm_page_heading + "\n"):
            inputs = _prompt_inputs(prompt)
            call = ("firm_page", inputs["firm"])
            answer = self._firm_page
        else:
            pytest.fail(f"summary runner received a non-summary prompt: {prompt.split(chr(10), 1)[0]!r}")
        self.calls.append(call)
        if self.on_call is not None:
            self.on_call(*call)
        if call == self.interrupt_at and not self._interrupted:
            self._interrupted = True
            raise KeyboardInterrupt
        if call in self.malformed and call not in self._malformed_sent:
            self._malformed_sent.add(call)
            stdout = "This answer is not in the requested format."
        else:
            stdout = answer(inputs)
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

    @staticmethod
    def _digest(inputs: dict) -> str:
        count = 1 + int(hashlib.sha256(inputs["source_id"].encode()).hexdigest(), 16) % 2
        themes = [{"label": label, "summary": summary, "points": points}
                  for label, summary, points in _THEMES[:count]]
        return json.dumps({
            "firm": inputs["firm"], "document_title": inputs["document_title"],
            "url": inputs["url"], "date": inputs["date"], "themes": themes, "stances": [],
        })

    @staticmethod
    def _firm_page(inputs: dict) -> str:
        links = [f"- [{source['title']}]({source['url']})" if source["url"] else f"- {source['title']}"
                 for source in inputs["sources"]]
        return "\n".join((
            f"# {inputs['firm']}", "",
            "This illustrative page summarizes the firm's invented outlook notes for testing.", "",
            "## Sources", *links, "",
        ))


# --------------------------------------------------------------------------- #
# Authorization, snapshots and interruption helpers
# --------------------------------------------------------------------------- #


def summary_authorization(plan: SummaryPlan, *, call_limit: int | None = None) -> SummaryAuthorization:
    """Owner approval for `plan`, with its proposed call limit unless one is given."""
    limit = plan.proposed_call_limit if call_limit is None else call_limit
    return SummaryAuthorization(plan.job_id, plan.summary_id, plan.sha256, limit)


def write_summary_authorization(
    path: Path, plan: SummaryPlan, *, call_limit: int | None = None,
) -> SummaryAuthorization:
    """Write the owner approval JSON that `SummaryAuthorization.load` reads, and return it."""
    approval = summary_authorization(plan, call_limit=call_limit)
    path.write_text(json.dumps({
        "job_id": approval.job_id, "summary_id": approval.summary_id,
        "plan_sha256": approval.plan_sha256, "call_limit": approval.call_limit,
    }, indent=2) + "\n", encoding="utf-8")
    return approval


def batch_snapshot(job_dir: Path) -> dict[str, str]:
    """SHA-256 of every batch file by relative POSIX path, excluding `summaries/` and lock files."""
    snapshot = {}
    for path in sorted(job_dir.rglob("*")):
        relative = path.relative_to(job_dir)
        if relative.parts[0] == "summaries" or path.name.endswith(".lock") or not path.is_file():
            continue
        snapshot[relative.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return snapshot


@contextmanager
def interrupt_once(owner: object, name: str) -> Iterator[list[int]]:
    """Make `owner.name` raise `KeyboardInterrupt` on its first call; yields a call counter list."""
    original = getattr(owner, name)
    calls: list[int] = []

    def wrapper(*args, **kwargs):
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            raise KeyboardInterrupt
        return original(*args, **kwargs)

    setattr(owner, name, wrapper)
    try:
        yield calls
    finally:
        setattr(owner, name, original)


def interrupt_binder() -> AbstractContextManager[list[int]]:
    """Make `summarize.bind_pages` raise `KeyboardInterrupt` once, then bind normally."""
    return interrupt_once(summarize, "bind_pages")
