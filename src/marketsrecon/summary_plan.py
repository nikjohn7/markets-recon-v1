"""Frozen summary plans bound to one completed batch's verified results.

A summary plan selects the summary stages, freezes the digest and firm-page
model settings, the binder options, the engine code and prompts, the included
sources and the expected firm pages. It records the batch plan hash, the
reconciliation receipt hash and the authoritative results hashes it was built
from, so any later change to those inputs makes the summary plan stale.
"""
from __future__ import annotations

import inspect
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Self

from marketsrecon import llm, summarize
from marketsrecon import results as rc
from marketsrecon.batch_plan import (
    BatchError, BatchPlan, ModelSettings, check_model_access, check_stage_models, engine_hashes, freeze_model_access,
)
from marketsrecon.model_access import ModelAccess, runner_for
from marketsrecon.engine_settings import resolve_engine_settings, resolve_model
from marketsrecon.ingest import slugify
from marketsrecon.recording import content_hash


SUMMARY_PLAN_VERSION = 1
SUMMARY_STAGES = ("digests", "firm_pages", "binder")
_SUMMARY_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
_PLAN_FIELDS = frozenset({
    "schema_version", "summary_id", "job_id", "batch", "stages", "settings", "sources", "firms",
    "implementation", "proposed_call_limit",
})
# Omitted for baseline requests through the subscription CLIs.
_OPTIONAL_FIELDS = frozenset({"model_access"})
# Summary stage -> the stage its model calls record, for per-stage API model IDs.
API_MODEL_STAGES = {"digest": "digest", "firm_page": "firm_page"}
# Summary stage -> the step's name in errors and on the dashboard.
STEP_NAMES = {"digest": "source digest", "firm_page": "firm page"}


def _hex(value: object, digits: int) -> bool:
    return isinstance(value, str) and re.fullmatch(f"[0-9a-f]{{{digits}}}", value) is not None


def validate_summary_id(summary_id: object) -> str:
    """Accept an operator-chosen ID of lowercase letters, digits and hyphens."""
    if not isinstance(summary_id, str) or _SUMMARY_ID.fullmatch(summary_id) is None:
        raise BatchError(
            "Summary ID must be 1 to 63 lowercase letters, digits or hyphens and start with a letter or digit",
        )
    return summary_id


def validate_stages(stages: Iterable[str]) -> tuple[str, ...]:
    """Accept a nonempty selection in which a later stage includes every earlier stage."""
    try:
        selected = tuple(stages)
    except TypeError as exc:
        raise BatchError("Summary stages must be a sequence of stage names") from exc
    if not selected or selected != SUMMARY_STAGES[:len(selected)]:
        raise BatchError(
            "Summary stages must be digests, digests and firm_pages, or digests, firm_pages and binder",
        )
    return selected


def default_digest_settings() -> ModelSettings:
    """Resolve the engine's current digest defaults, read when called."""
    return _resolve_defaults(summarize.DIGEST_ENGINE, summarize.DIGEST_MODEL, summarize.DIGEST_EFFORT)


def default_firm_page_settings() -> ModelSettings:
    """Resolve the engine's current firm-page defaults, read when called."""
    return _resolve_defaults(summarize.FIRMPAGE_ENGINE, summarize.FIRMPAGE_MODEL, summarize.FIRMPAGE_EFFORT)


def _resolve_defaults(engine: str, default_model: str | None, effort: str | None) -> ModelSettings:
    # The summary command fills an omitted model the same way before calling the engine.
    model = resolve_model(engine, None, default_model)
    try:
        model, effort = resolve_engine_settings(engine, model, effort)
    except (KeyError, ValueError) as exc:
        raise BatchError("Default summary model settings cannot be honored") from exc
    settings = ModelSettings(engine, model, effort)
    settings.verify()
    return settings


def max_repair_attempts() -> int:
    """The engine's default number of repair calls after an invalid response."""
    default = inspect.signature(llm.call_parsed).parameters["max_repair_attempts"].default
    if type(default) is not int or default < 0:
        raise BatchError("The engine's repair attempt default cannot be honored")
    return default


def proposed_call_limit(source_count: int, firm_count: int) -> int:
    """Budget two full passes, with every repair, for each digest and firm page."""
    return 2 * (1 + max_repair_attempts()) * (source_count + firm_count)


@dataclass(frozen=True, slots=True)
class SummarySettings:
    """Frozen stage settings; unselected stages carry null or default values."""

    digest: ModelSettings
    firm_page: ModelSettings | None
    binder_title: str | None
    format_markdown: bool

    @classmethod
    def from_payload(cls, payload: dict) -> SummarySettings:
        if set(payload) != {"digest", "firm_page", "binder_title", "format_markdown"}:
            raise ValueError("invalid summary settings fields")
        return cls(
            ModelSettings(**payload["digest"]),
            None if payload["firm_page"] is None else ModelSettings(**payload["firm_page"]),
            payload["binder_title"], payload["format_markdown"],
        )

    def verify(self, stages: tuple[str, ...]) -> None:
        if not isinstance(self.digest, ModelSettings):
            raise BatchError("Frozen digest settings cannot be honored")
        self.digest.verify()
        if ("firm_pages" in stages) != (self.firm_page is not None):
            raise BatchError("Firm-page settings must be frozen exactly when firm pages are selected")
        if self.firm_page is not None:
            if not isinstance(self.firm_page, ModelSettings):
                raise BatchError("Frozen firm-page settings cannot be honored")
            self.firm_page.verify()
        if type(self.format_markdown) is not bool:
            raise BatchError("The binder Markdown formatting option must be boolean")
        if self.binder_title is not None and (not isinstance(self.binder_title, str) or not self.binder_title.strip()):
            raise BatchError("The binder title must be a nonblank string when supplied")
        if "binder" not in stages and (self.binder_title is not None or self.format_markdown):
            raise BatchError("Binder options require the binder stage")


@dataclass(frozen=True, slots=True)
class BatchBinding:
    """The verified batch inputs a summary plan was built from."""

    batch_plan_sha256: str
    reconcile_receipt_sha256: str
    results_sha256: str
    results_content_sha256: str


@dataclass(frozen=True, slots=True)
class IncludedSource:
    """A source with a document in the authoritative results, in manifest order."""

    source_id: str
    unit_id: str
    unit_receipt_sha256: str
    document_version_id: str


@dataclass(frozen=True, slots=True)
class ExpectedFirm:
    """One firm page the firm-page stage must write, named as the engine names it."""

    firm_key: str
    firm: str
    page: str


@dataclass(frozen=True, slots=True)
class SummaryPlan:
    schema_version: int
    summary_id: str
    job_id: str
    batch: BatchBinding
    stages: tuple[str, ...]
    settings: SummarySettings
    sources: tuple[IncludedSource, ...]
    firms: tuple[ExpectedFirm, ...]
    implementation: tuple[tuple[str, str], ...]
    proposed_call_limit: int
    model_access: ModelAccess | None = field(default=None, metadata={"record_if_nonempty": True})

    @property
    def sha256(self) -> str:
        return content_hash(self)

    @property
    def stage_engines(self) -> dict[str, str]:
        engines = {"digest": self.settings.digest.engine}
        if self.settings.firm_page is not None:
            engines["firm_page"] = self.settings.firm_page.engine
        return engines

    def model_runner(self, runner):
        """Fail unless API-mode keys are set; then the runner for this plan's model access."""
        check_model_access(self.model_access, self.stage_engines, environment=True)
        return runner if runner is not None else runner_for(self.model_access, API_MODEL_STAGES)

    @classmethod
    def from_payload(cls, payload: dict) -> Self:
        """Rebuild a sealed plan and reject unknown fields or a changed hash."""
        try:
            if not isinstance(payload, dict) or set(payload) - _OPTIONAL_FIELDS != _PLAN_FIELDS:
                raise ValueError("invalid summary plan fields")
            plan = cls(
                schema_version=payload["schema_version"],
                summary_id=payload["summary_id"],
                job_id=payload["job_id"],
                batch=BatchBinding(**payload["batch"]),
                stages=tuple(payload["stages"]),
                settings=SummarySettings.from_payload(payload["settings"]),
                sources=tuple(IncludedSource(**row) for row in payload["sources"]),
                firms=tuple(ExpectedFirm(**row) for row in payload["firms"]),
                implementation=tuple(tuple(entry) for entry in payload["implementation"]),
                proposed_call_limit=payload["proposed_call_limit"],
                model_access=ModelAccess.from_payload(payload["model_access"]) if "model_access" in payload else None,
            )
            if plan.sha256 != content_hash(payload):
                raise ValueError("invalid summary plan values")
            plan.check_fields()
            return plan
        except (AttributeError, TypeError, ValueError, KeyError, BatchError) as exc:
            raise BatchError("Invalid frozen summary plan") from exc

    def check_fields(self) -> None:
        """Check the plan's own structure without consulting the engine or the batch."""
        if type(self.schema_version) is not int or self.schema_version != SUMMARY_PLAN_VERSION:
            raise BatchError("Summary plan version cannot be honored")
        validate_summary_id(self.summary_id)
        validate_stages(self.stages)
        if not _hex(self.job_id, 32):
            raise BatchError("Summary plan has an invalid batch job ID")
        if not all(_hex(value, 64) for value in (
            self.batch.batch_plan_sha256, self.batch.reconcile_receipt_sha256,
            self.batch.results_sha256, self.batch.results_content_sha256,
        )):
            raise BatchError("Summary plan has an invalid batch binding")
        if not self.sources:
            raise BatchError("Summary plan has no included sources")
        source_ids = [source.source_id for source in self.sources]
        if len(set(source_ids)) != len(source_ids) or len({s.document_version_id for s in self.sources}) != len(source_ids):
            raise BatchError("Summary plan repeats an included source or document")
        for source in self.sources:
            if (not all(isinstance(value, str) and value for value in (
                    source.source_id, source.unit_id, source.document_version_id))
                    or not _hex(source.unit_receipt_sha256, 64) or "/" in source.source_id
                    or source.source_id in {".", ".."}):
                raise BatchError(f"Summary plan has an invalid included source: {source.source_id}")
        if ("firm_pages" in self.stages) != bool(self.firms):
            raise BatchError("Expected firm pages must be listed exactly when firm pages are selected")
        pages = [firm.page for firm in self.firms]
        if len(set(pages)) != len(pages) or len({firm.firm_key for firm in self.firms}) != len(pages):
            raise BatchError("Summary plan repeats a firm or firm page name")
        for firm in self.firms:
            if (not all(isinstance(value, str) and value for value in (firm.firm_key, firm.firm, firm.page))
                    or firm.page != slugify(firm.firm)):
                raise BatchError(f"Summary plan has an invalid firm page: {firm.page}")
        if (not self.implementation
                or not all(len(entry) == 2 and all(isinstance(item, str) for item in entry)
                           for entry in self.implementation)):
            raise BatchError("Summary plan has an invalid implementation record")
        if type(self.proposed_call_limit) is not int or self.proposed_call_limit < 1:
            raise BatchError("Summary plan has an invalid proposed call limit")

    def verify(self) -> None:
        """Check the structure, frozen settings and frozen engine code and prompts."""
        self.check_fields()
        if not isinstance(self.settings, SummarySettings):
            raise BatchError("Frozen summary settings cannot be honored")
        self.settings.verify(self.stages)
        check_model_access(self.model_access, self.stage_engines)
        stages = {"digest": self.settings.digest}
        if self.settings.firm_page is not None:
            stages["firm_page"] = self.settings.firm_page
        check_stage_models(stages, self.model_access, STEP_NAMES)
        if self.implementation != engine_hashes():
            raise BatchError("Frozen engine code, prompts, taxonomy or schema changed")


def included_sources(
    batch_plan: BatchPlan, unit_receipts: Mapping[str, str], data: rc.ResultsFile,
) -> tuple[IncludedSource, ...]:
    """Every manifest source with a document in the results, in manifest order.

    `unit_receipts` maps each unit ID to its verified receipt hash. Sources
    whose ingestion failed have no document and are excluded.
    """
    unit_of = {source_id: unit.unit_id for unit in batch_plan.units for source_id in unit.source_ids}
    documents: dict[str, rc.DocumentVersion] = {}
    for document in data.documents:
        if document.source_id not in unit_of:
            raise BatchError(f"Results document is absent from the batch manifest: {document.source_id}")
        if document.source_id in documents:
            raise BatchError(f"Results hold more than one document for source: {document.source_id}")
        documents[document.source_id] = document
    included = []
    for source in batch_plan.manifest.sources:
        document = documents.get(source.source_id)
        if document is None:
            continue
        unit_id = unit_of[source.source_id]
        if unit_id not in unit_receipts:
            raise BatchError(f"Missing verified unit receipt for source: {source.source_id}")
        included.append(IncludedSource(source.source_id, unit_id, unit_receipts[unit_id], document.document_version_id))
    return tuple(included)


def expected_firms(data: rc.ResultsFile) -> tuple[ExpectedFirm, ...]:
    """Name every firm page exactly as `summarize.run_firmpages` writes it.

    The engine collects each firm's documents and the documents its results
    cite, takes the display name from the firm's first result (or its first
    document by title), and writes `slugify(firm)` pages in firm-key order.
    Two firms that map to the same page name would overwrite each other, so
    they fail plan creation.
    """
    documents = {document.document_version_id: document for document in data.documents}
    passages = {passage.passage_id: passage for passage in data.passages}
    finals_by_firm: dict[str, list[rc.AuthoritativeResult]] = {}
    docs_by_firm: dict[str, dict[str, rc.DocumentVersion]] = {}
    for document in data.documents:
        docs_by_firm.setdefault(document.firm_key, {})[document.document_version_id] = document
    for result in rc.results_by_firm(data):
        finals_by_firm.setdefault(result.firm_key, []).append(result)
        firm_docs = docs_by_firm.setdefault(result.firm_key, {})
        for key in result.passage_ids:
            document = documents[passages[key].document_version_id]
            firm_docs[document.document_version_id] = document

    firms = []
    pages: dict[str, str] = {}
    for firm_key in sorted(docs_by_firm):
        docs = sorted(docs_by_firm[firm_key].values(),
                      key=lambda doc: (doc.title, doc.source_id, doc.document_version_id))
        results = finals_by_firm.get(firm_key, [])
        firm = results[0].firm if results else docs[0].firm
        page = slugify(firm)
        if page in pages:
            raise BatchError(f"Firms {pages[page]!r} and {firm_key!r} would share the firm page name {page!r}")
        pages[page] = firm_key
        firms.append(ExpectedFirm(firm_key, firm, page))
    return tuple(firms)


def build_summary_plan(
    summary_id: str, batch_plan: BatchPlan, unit_receipts: Mapping[str, str], data: rc.ResultsFile, *,
    reconcile_receipt_sha256: str, results_sha256: str, stages: Iterable[str] = SUMMARY_STAGES,
    title: str | None = None, format_markdown: bool | None = None,
    digest: ModelSettings | None = None, firm_page: ModelSettings | None = None,
    access: ModelAccess | None = None,
) -> SummaryPlan:
    """Freeze a verified summary plan from a completed batch's verified records.

    Omitted digest and firm-page settings resolve from the engine's defaults
    at this call. Supplied settings must already be fully resolved. Omitted
    Markdown formatting is on exactly when the binder stage is selected; the
    plan freezes the resolved value. ``access`` chooses subscription or API
    access per model family and needs its API keys set.
    """
    summary_id = validate_summary_id(summary_id)
    selected = validate_stages(stages)
    if "firm_pages" not in selected and firm_page is not None:
        raise BatchError("Firm-page settings require the firm_pages stage")
    settings = SummarySettings(
        digest if digest is not None else default_digest_settings(),
        None if "firm_pages" not in selected else (firm_page if firm_page is not None else default_firm_page_settings()),
        title, ("binder" in selected) if format_markdown is None else format_markdown,
    )
    sources = included_sources(batch_plan, unit_receipts, data)
    if not sources:
        raise BatchError("The batch results hold no documents to summarize")
    if (settings.digest.engine == "codex" and access and access.request_policy
            and any(document.source_type != "md" for document in data.documents)):
        raise BatchError("GPT document summaries require native Markdown for every included document")
    firms = expected_firms(data) if "firm_pages" in selected else ()
    plan = SummaryPlan(
        SUMMARY_PLAN_VERSION, summary_id, batch_plan.job_id,
        BatchBinding(batch_plan.sha256, reconcile_receipt_sha256, results_sha256, data.content_sha256),
        selected, settings, sources, firms, engine_hashes(), proposed_call_limit(len(sources), len(firms)),
    )
    frozen_access = freeze_model_access(access, plan.stage_engines)
    if frozen_access is not None:
        plan = replace(plan, model_access=frozen_access)
    plan.verify()
    return plan
