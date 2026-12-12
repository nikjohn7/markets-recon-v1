"""Ordered batch inputs, resolved engine settings, and frozen execution plans."""
from __future__ import annotations

import csv
import hashlib
import io
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from math import ceil
from pathlib import Path

import pdfplumber

from marketsrecon import ingest, model_access, provenance, run
from marketsrecon.engine_settings import resolve_engine_settings
from marketsrecon.llm import ENGINE_CONFIGS
from marketsrecon.recording import content_hash
from marketsrecon.resources import PACKAGE_ROOT


PLAN_VERSION = 2
DEFAULT_OUTPUTS = ("reconcile", "export")
MODEL_STAGES = ("analyze", "checker", "arbiter", "quote_visual", "evidence")
RECONCILE_STAGE = "reconcile"
# Batch reconciliation profile: only the near-leaf step calls the model.
DEFAULT_RECONCILE_ENGINE = "codex"
DEFAULT_RECONCILE_MODEL = "gpt-6.2-sol"
DEFAULT_RECONCILE_EFFORT = "medium"
# Near-leaf allowance: one request per four sources, two passes, each with up to two repairs.
RECONCILE_REPAIR_ATTEMPTS = 2
RECONCILE_SOURCES_PER_ALLOWANCE = 4
# Proposed extraction calls for each text or paired PDF chunk, which
# covers the analysis, checker, arbiter, visual, evidence and repair calls.
CALLS_PER_CHUNK = 20
# Plan stage -> the stage its model calls record, for per-stage API model IDs.
# The quote visual setting also covers the qualifier visual check.
API_MODEL_STAGES = {
    "analyze": "analyze", "checker": "checker", "arbiter": "arbiter", "quote_visual": "visual_verifier",
    "evidence": "shared_evidence", RECONCILE_STAGE: "reconcile_nearleaf",
}
# Plan stage -> the step's name in errors and on the dashboard.
STEP_NAMES = {
    "analyze": "extraction", "checker": "checker", "arbiter": "arbiter", "quote_visual": "visual check",
    "evidence": "shared evidence", RECONCILE_STAGE: "near-leaf reconciliation", "grouper": "group resolution",
}


class BatchError(RuntimeError):
    """A batch input, persisted record, or execution requirement failed."""


# A job that stopped because a provider refused model access records this prefix and the provider's message.
ACCESS_REFUSED = "Model access refused"


def choose_model_access(
    claude: str = model_access.SUBSCRIPTION, gpt: str = model_access.SUBSCRIPTION,
    api_models: Mapping[str, str] | None = None, request_mode: str = "baseline",
) -> model_access.ModelAccess:
    """The operator's model access choices for a new plan, read with the current environment."""
    try:
        return model_access.choose(claude=claude, gpt=gpt, api_models=api_models, request_mode=request_mode)
    except model_access.ModelAccessError as exc:
        raise BatchError(str(exc)) from None


def check_model_access(
    access: model_access.ModelAccess | None, stage_engines: Mapping[str, str], *, environment: bool = False,
) -> None:
    """Verify frozen model access against the plan's stages, and with ``environment`` its keys."""
    if access is None:
        return
    try:
        if access.is_default:
            raise model_access.ModelAccessError("Default model access is not recorded in a plan")
        access.verify(stage_engines)
        if environment:
            access.require_environment()
    except model_access.ModelAccessError as exc:
        raise BatchError(str(exc)) from None


def freeze_model_access(
    access: model_access.ModelAccess | None, stage_engines: Mapping[str, str],
) -> model_access.ModelAccess | None:
    if access is None:
        return None
    try:
        return model_access.freeze(access, stage_engines)
    except model_access.ModelAccessError as exc:
        raise BatchError(str(exc)) from None


def check_stage_models(
    stages: Mapping[str, ModelSettings], access: model_access.ModelAccess | None,
    names: Mapping[str, str] = STEP_NAMES,
) -> None:
    """Fail unless every step's model suits its model family and that family's access mode.

    A step's frozen model is the name its engine uses, so it is checked as a
    subscription model. An API model ID for the step is checked against the
    family's API models, which for GPT means any provider model ID that does
    not name a Claude model.
    """
    try:
        effective = access if access is not None else model_access.ModelAccess()
        api_models = dict(effective.api_models)
        for stage, settings in stages.items():
            family = model_access.ENGINE_FAMILY[settings.engine]
            step = names.get(stage, stage)
            model_access.check_model(step, family, model_access.SUBSCRIPTION, settings.model)
            if stage in api_models:
                model_access.check_model(step, family, effective.mode(settings.engine), api_models[stage])
    except model_access.ModelAccessError as exc:
        raise BatchError(str(exc)) from None
    except (AttributeError, KeyError, TypeError, ValueError):
        raise BatchError("Frozen model settings cannot be honored") from None


def access_in_use(access: model_access.ModelAccess | None) -> dict:
    """The effective model access of a frozen plan, defaults included."""
    return (access or model_access.ModelAccess()).describe()


def file_sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


@dataclass(frozen=True, slots=True)
class FrozenFile:
    path: Path
    sha256: str
    size: int

    @classmethod
    def capture(cls, path: str | Path) -> FrozenFile:
        try:
            resolved = Path(path).resolve(strict=True)
            if not resolved.is_file():
                raise ValueError("input is not a regular file")
            return cls(resolved, file_sha256(resolved), resolved.stat().st_size)
        except (OSError, ValueError) as exc:
            raise BatchError(f"Cannot capture input file {path}") from exc

    @classmethod
    def from_payload(cls, payload: dict) -> FrozenFile:
        return cls(Path(payload["path"]), payload["sha256"], payload["size"])

    def verify(self) -> None:
        try:
            current = self.capture(self.path)
        except BatchError as exc:
            raise BatchError(f"Cannot verify frozen input: {self.path}") from exc
        if not self.path.is_absolute() or self != current:
            raise BatchError(f"Frozen input changed: {self.path}")


@dataclass(frozen=True, slots=True)
class FrozenSource:
    source_id: str
    firm: str
    date: str
    source: str
    url: str
    local_file: FrozenFile
    pdf_file: FrozenFile | None
    group: str

    @classmethod
    def from_payload(cls, payload: dict) -> FrozenSource:
        data = dict(payload)
        data["local_file"] = FrozenFile.from_payload(data["local_file"])
        if data["pdf_file"] is not None:
            data["pdf_file"] = FrozenFile.from_payload(data["pdf_file"])
        return cls(**data)

    def csv_row(self) -> dict[str, str]:
        return {
            "firm": self.firm,
            "date": self.date,
            "source": self.source,
            "url": self.url,
            "local_file": str(self.local_file.path),
            "pdf_file": str(self.pdf_file.path) if self.pdf_file else "",
        }

    @property
    def pdf_only(self) -> bool:
        """True when the source's own file is a PDF, read as a PDF source with no Markdown."""
        return self.local_file.path.suffix.lower() == ".pdf"

    def engine_source(self) -> ingest.SourceRecord:
        return ingest.SourceRecord(
            self.source_id, self.firm, self.date, self.source, self.url,
            ingest.resolve_url(self.url), "pdf" if self.pdf_only else "md", self.local_file.path,
            self.pdf_file.path if self.pdf_file else None,
        )


@dataclass(frozen=True, slots=True)
class FrozenManifest:
    source_csv: FrozenFile
    sources: tuple[FrozenSource, ...]
    has_group_column: bool

    @property
    def sha256(self) -> str:
        return content_hash(self)

    @classmethod
    def from_payload(cls, payload: dict) -> FrozenManifest:
        return cls(
            FrozenFile.from_payload(payload["source_csv"]),
            tuple(FrozenSource.from_payload(row) for row in payload["sources"]),
            payload["has_group_column"],
        )

    def verify(self) -> None:
        self.source_csv.verify()
        for source in self.sources:
            source.local_file.verify()
            if source.pdf_file:
                source.pdf_file.verify()


def _input_file(raw: str, root: Path, field: str, suffixes: frozenset[str]) -> FrozenFile:
    path = root / raw
    if not raw or path.suffix.lower() not in suffixes:
        raise BatchError(f"{field} requires a local {' or '.join(sorted(suffixes))} file")
    frozen = FrozenFile.capture(path)
    if frozen.path.suffix.lower() not in suffixes:
        raise BatchError(f"{field} resolves to an unsupported file type")
    return frozen


# A source's own file: Markdown, optionally paired with a PDF, or a PDF read as a PDF source.
LOCAL_FILE_SUFFIXES = ingest.MARKDOWN_SUFFIXES | frozenset({".pdf"})


def freeze_manifest(source_csv: str | Path) -> FrozenManifest:
    """Read local-only source rows in order using the engine's column aliases."""
    try:
        path = Path(source_csv).resolve(strict=True)
        if not path.is_file():
            raise BatchError("Source CSV must be a regular file")
        raw = path.read_bytes()
        rows = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
        columns = {}
        for header in rows.fieldnames or ():
            key = "group" if header.strip().lower() == "group" else ingest._match_header_alias(header)
            if key is not None:
                if key in columns:
                    raise BatchError(f"Source CSV has multiple columns for {key}")
                columns[key] = header

        required = {"firm", "source", "url", "local_file"}
        if missing := required - columns.keys():
            raise BatchError(f"Source CSV needs columns: {', '.join(sorted(missing))}")

        sources = []
        seen_ids = set()
        for row_number, row in enumerate(rows, 2):
            if None in row or any(value is None for value in row.values()):
                raise BatchError(f"Source CSV row {row_number} does not match the header")
            fields = {key: row[header].strip() for key, header in columns.items()}
            firm, title = fields["firm"], fields["source"]
            if not firm or not title or any("\x00" in field for field in fields.values()):
                raise BatchError(f"Source CSV row {row_number} needs a valid firm and source title")
            source_id = ingest.slugify(f"{firm} {title}")
            if source_id in seen_ids:
                raise BatchError(f"Duplicate source identity at CSV row {row_number}: {source_id}")
            seen_ids.add(source_id)
            try:
                local = _input_file(fields["local_file"], path.parent, "local_file", LOCAL_FILE_SUFFIXES)
                pdf_raw = fields.get("pdf_file", "")
                if pdf_raw and local.path.suffix.lower() == ".pdf":
                    raise BatchError("pdf_file pairs a PDF with a Markdown local_file; clear it for a PDF local_file")
                pdf = _input_file(pdf_raw, path.parent, "pdf_file", frozenset({".pdf"})) if pdf_raw else None
                ingest.resolve_url(fields["url"])
            except (BatchError, ValueError) as exc:
                raise BatchError(f"Invalid source input at CSV row {row_number}: {exc}") from exc
            sources.append(FrozenSource(
                source_id, firm, fields.get("date", ""), title, fields["url"],
                local, pdf, fields.get("group", ""),
            ))
    except (OSError, UnicodeError, csv.Error, ValueError) as exc:
        raise BatchError(f"Cannot read source CSV {source_csv}: {exc}") from exc
    if not sources:
        raise BatchError("Source CSV must contain at least one source")
    return FrozenManifest(
        FrozenFile(path, hashlib.sha256(raw).hexdigest(), len(raw)), tuple(sources), "group" in columns,
    )


@dataclass(frozen=True, slots=True)
class ModelSettings:
    engine: str
    model: str
    effort: str

    def verify(self) -> None:
        if (not all(isinstance(value, str) and value for value in (self.engine, self.model, self.effort))
                or self.engine not in ENGINE_CONFIGS):
            raise BatchError("Frozen model settings cannot be honored")
        try:
            resolved = resolve_engine_settings(self.engine, self.model, self.effort)
        except ValueError as exc:
            raise BatchError("Frozen model settings cannot be honored") from exc
        if resolved != (self.model, self.effort):
            raise BatchError("Frozen model settings cannot be honored")


def default_model_settings(stage: str) -> ModelSettings:
    if stage == RECONCILE_STAGE:
        return ModelSettings(DEFAULT_RECONCILE_ENGINE, DEFAULT_RECONCILE_MODEL, DEFAULT_RECONCILE_EFFORT)
    if stage not in (*MODEL_STAGES, "grouper"):
        raise BatchError(f"Unknown model stage: {stage}")
    parser = run.build_parser()
    prefix = "" if stage == "analyze" else f"{stage}_"
    engine = parser.get_default(f"{prefix}engine")
    model = parser.get_default(f"{prefix}model")
    if stage == "analyze" and engine == "codex" and model is None:
        model = run.DEFAULT_ANALYZE_CODEX_MODEL
    if stage == "evidence" and engine == "codex" and model is None:
        model = run.sharedevidence.DEFAULT_MODEL
    model, effort = resolve_engine_settings(engine, model, parser.get_default(f"{prefix}effort"))
    return ModelSettings(engine, model, effort)


@dataclass(frozen=True, slots=True)
class ExtractionSettings:
    analyze: ModelSettings
    checker: ModelSettings
    arbiter: ModelSettings
    quote_visual: ModelSettings
    evidence: ModelSettings
    checker_context: bool
    evidence_gate: bool
    text_layout: str
    text_target_chars: int
    text_max_chars: int
    analyze_prompt: str
    reconcile: ModelSettings
    reconcile_use_model: bool
    reconcile_near_leaf: bool
    reconcile_qualifier_mode: bool

    @classmethod
    def from_payload(cls, payload: dict) -> ExtractionSettings:
        return cls(**{key: ModelSettings(**value) if key in (*MODEL_STAGES, RECONCILE_STAGE) else value
                      for key, value in payload.items()})

    @property
    def reconcile_calls_model(self) -> bool:
        return self.reconcile_use_model and self.reconcile_near_leaf

    def verify(self) -> None:
        for stage in (*MODEL_STAGES, RECONCILE_STAGE):
            getattr(self, stage).verify()
        switches = (self.checker_context, self.evidence_gate, self.reconcile_use_model,
                    self.reconcile_near_leaf, self.reconcile_qualifier_mode)
        if any(type(value) is not bool for value in switches):
            raise BatchError("Frozen extraction switches must be boolean")
        if self.text_layout not in ingest.TEXT_LAYOUTS:
            raise BatchError("Frozen text layout cannot be honored")
        # The engine splits whole documents at its own fixed sizes only.
        if (type(self.text_target_chars) is not int or type(self.text_max_chars) is not int
                or (self.text_target_chars, self.text_max_chars)
                != (ingest.WHOLE_DOCUMENT_TARGET_CHARS, ingest.WHOLE_DOCUMENT_MAX_CHARS)):
            raise BatchError("Frozen text sizes cannot be honored")
        prompt = Path(self.analyze_prompt)
        if prompt.parts != ("prompts", prompt.name) or not (PACKAGE_ROOT / prompt).is_file():
            raise BatchError("Frozen extraction prompt cannot be honored")

    def pipeline_options(self) -> dict:
        options = {
            "checker_context": self.checker_context, "evidence_gate": self.evidence_gate,
            "text_layout": self.text_layout, "analyze_prompt": PACKAGE_ROOT / self.analyze_prompt,
        }
        for stage in MODEL_STAGES:
            prefix = "" if stage == "analyze" else f"{stage}_"
            model = getattr(self, stage)
            options.update({f"{prefix}engine": model.engine, f"{prefix}model": model.model,
                            f"{prefix}effort": model.effort})
        return options


def default_extraction_settings() -> ExtractionSettings:
    parser = run.build_parser()
    return ExtractionSettings(
        **{stage: default_model_settings(stage) for stage in MODEL_STAGES},
        checker_context=parser.get_default("checker_context"),
        evidence_gate=not parser.get_default("no_evidence_gate"),
        text_layout=parser.get_default("text_layout") or ingest.DEFAULT_TEXT_LAYOUT,
        text_target_chars=ingest.WHOLE_DOCUMENT_TARGET_CHARS,
        text_max_chars=ingest.WHOLE_DOCUMENT_MAX_CHARS,
        analyze_prompt=run.QUALIFIER_REVISED_ANALYZE_PROMPT.relative_to(PACKAGE_ROOT).as_posix(),
        reconcile=default_model_settings(RECONCILE_STAGE),
        reconcile_use_model=True,
        reconcile_near_leaf=True,
        reconcile_qualifier_mode=True,
    )


def engine_hashes() -> tuple[tuple[str, str], ...]:
    hashes = provenance.file_hashes()
    hashes["results_schema.json"] = file_sha256(PACKAGE_ROOT / "results_schema.json")
    return tuple(sorted(hashes.items()))


@dataclass(frozen=True, slots=True)
class ResolvedGroup:
    group_id: str
    source_ids: tuple[str, ...]
    note: str = ""

    @classmethod
    def from_payload(cls, payload: dict) -> ResolvedGroup:
        return cls(payload["group_id"], tuple(payload["source_ids"]), payload["note"])


@dataclass(frozen=True, slots=True)
class GroupBinding:
    notes: FrozenFile
    request_sha256: str
    receipt_sha256: str
    groups: tuple[ResolvedGroup, ...]
    warnings: tuple[str, ...] = ()

    @classmethod
    def from_payload(cls, payload: dict) -> GroupBinding:
        return cls(
            FrozenFile.from_payload(payload["notes"]), payload["request_sha256"], payload["receipt_sha256"],
            tuple(ResolvedGroup.from_payload(group) for group in payload["groups"]), tuple(payload["warnings"]),
        )


@dataclass(frozen=True, slots=True)
class BatchUnit:
    unit_id: str
    source_ids: tuple[str, ...]
    group_id: str | None


def _column_groups(manifest: FrozenManifest) -> tuple[ResolvedGroup, ...]:
    members: dict[str, list[str]] = {}
    for source in manifest.sources:
        if source.group:
            members.setdefault(source.group, []).append(source.source_id)
    return tuple(ResolvedGroup(label, tuple(source_ids)) for label, source_ids in members.items())


def build_units(
    manifest: FrozenManifest, grouping: GroupBinding | None = None,
) -> tuple[BatchUnit, ...]:
    columns = _column_groups(manifest)
    groups = grouping.groups if grouping is not None else columns
    if grouping is not None and manifest.has_group_column:
        column_members = {frozenset(group.source_ids) for group in columns if len(group.source_ids) > 1}
        notes_members = {frozenset(group.source_ids) for group in groups}
        if column_members != notes_members:
            raise BatchError("Group column memberships disagree with the notes resolution")

    positions = {source.source_id: index for index, source in enumerate(manifest.sources)}
    assigned = {}
    group_ids = set()
    for group in groups:
        if not group.group_id or group.group_id in group_ids or not group.source_ids:
            raise BatchError("Grouping contains a blank or repeated group or an empty membership")
        if grouping is not None and len(group.source_ids) < 2:
            raise BatchError("Resolved note does not group at least two sources")
        group_ids.add(group.group_id)
        if any(source_id not in positions or source_id in assigned for source_id in group.source_ids):
            raise BatchError("Grouping contains unknown or repeated sources")
        if len(set(group.source_ids)) != len(group.source_ids):
            raise BatchError("Grouping contains repeated sources")
        members = tuple(sorted(group.source_ids, key=positions.__getitem__))
        for source_id in members:
            assigned[source_id] = members, group.group_id

    if group_ids.intersection(positions.keys() - assigned.keys()):
        raise BatchError("Group label conflicts with a standalone source ID")

    units = []
    for source in manifest.sources:
        members, group_id = assigned.get(source.source_id, ((source.source_id,), None))
        if source.source_id == members[0]:
            units.append(BatchUnit(f"unit-{len(units) + 1:04d}", members, group_id))
    return tuple(units)


def reconcile_call_allowance(manifest: FrozenManifest, settings: ExtractionSettings) -> int:
    """Budget two passes of near-leaf requests, each with its repair calls."""
    if not settings.reconcile_calls_model:
        return 0
    requests = max(1, ceil(len(manifest.sources) / RECONCILE_SOURCES_PER_ALLOWANCE))
    return 2 * (1 + RECONCILE_REPAIR_ATTEMPTS) * requests


def source_chunk_count(source: FrozenSource, text_layout: str = ingest.DEFAULT_TEXT_LAYOUT) -> int:
    """Count the Markdown text chunks the engine's chunker makes for `source` offline.

    Text that cannot be read fails at ingest before any model call, so it
    counts as one chunk here and the plan still freezes. A PDF source counts
    the engine's page chunks.
    """
    if source.pdf_only:
        try:
            with pdfplumber.open(source.local_file.path) as pdf:
                pages = len(pdf.pages)
        except Exception:
            return 1
        return max(1, ceil(pages / ingest.PDF_PAGE_CHUNK_SIZE))
    try:
        markdown = source.local_file.path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return 1
    text, blocks = ingest._markdown_snapshot(markdown)
    # The chunker only records the snapshot path; nothing is written here.
    return len(ingest._text_chunks(Path("snapshot.txt"), text, blocks, text_layout))


def _pdf_chunk_bound(pdf_file: FrozenFile | None) -> int:
    """Bound flagged runs without extracting text or graphics during planning."""
    if pdf_file is None:
        return 0
    try:
        # Enumerate physical pages with the same parser as the inventory.
        with pdfplumber.open(pdf_file.path) as pdf:
            pages = len(pdf.pages)
    except Exception:
        # A malformed PDF can fail in the parser or in page construction.
        # Keep the source in the plan so ingest records its failure.
        return 1
    # Consecutive chunk starts require a full chunk or an intervening
    # unflagged page. Alternating flags attain the bound for sizes >= 2.
    spacing = min(2, ingest.PDF_PAGE_CHUNK_SIZE)
    return max(1, ceil(pages / spacing))


def proposed_call_limit(
    manifest: FrozenManifest, grouping_calls: int, reconcile_calls: int = 0,
    text_layout: str = ingest.DEFAULT_TEXT_LAYOUT,
) -> int:
    """Allow for text chunks, the maximum flagged PDF chunks, grouping and reconciliation."""
    per_source = 0
    for source in manifest.sources:
        chunks = source_chunk_count(source, text_layout) + _pdf_chunk_bound(source.pdf_file)
        per_source += CALLS_PER_CHUNK * chunks
    return grouping_calls + per_source + reconcile_calls


@dataclass(frozen=True, slots=True)
class BatchPlan:
    schema_version: int
    job_id: str
    manifest: FrozenManifest
    settings: ExtractionSettings
    implementation: tuple[tuple[str, str], ...]
    units: tuple[BatchUnit, ...]
    grouping: GroupBinding | None
    outputs: tuple[str, ...]
    reconcile_call_allowance: int
    proposed_call_limit: int
    export_stem: str
    # Omitted for baseline requests through the subscription CLIs.
    model_access: model_access.ModelAccess | None = field(default=None, metadata={"record_if_nonempty": True})

    @property
    def sha256(self) -> str:
        return content_hash(self)

    @property
    def stage_engines(self) -> dict[str, str]:
        return {stage: getattr(self.settings, stage).engine for stage in API_MODEL_STAGES}

    @classmethod
    def from_payload(cls, payload: dict) -> BatchPlan:
        if isinstance(payload, dict) and type(payload.get("schema_version")) is int \
                and payload["schema_version"] < PLAN_VERSION:
            raise BatchError(
                f"This job's plan was frozen by an earlier engine version (plan version "
                f"{payload['schema_version']}); this engine cannot run, resume, inspect, or summarize it. "
                "Freeze a new plan in a new job directory."
            )
        try:
            data = dict(payload)
            data.update(
                manifest=FrozenManifest.from_payload(data["manifest"]),
                settings=ExtractionSettings.from_payload(data["settings"]),
                implementation=tuple(tuple(entry) for entry in data["implementation"]),
                units=tuple(BatchUnit(row["unit_id"], tuple(row["source_ids"]), row["group_id"])
                            for row in data["units"]),
                grouping=GroupBinding.from_payload(data["grouping"]) if data["grouping"] is not None else None,
                outputs=tuple(data["outputs"]),
            )
            if "model_access" in data:
                data["model_access"] = model_access.ModelAccess.from_payload(data["model_access"])
            plan = cls(**data)
            if plan.sha256 != content_hash(payload):
                raise ValueError("invalid plan fields")
            return plan
        except (AttributeError, TypeError, ValueError, KeyError) as exc:
            raise BatchError("Invalid frozen batch plan") from exc

    def verify(self) -> None:
        if self.schema_version != PLAN_VERSION or self.outputs not in (("reconcile",), DEFAULT_OUTPUTS):
            raise BatchError("Frozen plan version or outputs cannot be honored")
        if self.export_stem != "output-client":
            raise BatchError("Frozen publication settings cannot be honored")
        if self.units != build_units(self.manifest, self.grouping):
            raise BatchError("Frozen processing units do not match the manifest")
        self.settings.verify()
        if self.reconcile_call_allowance != reconcile_call_allowance(self.manifest, self.settings):
            raise BatchError("Frozen reconciliation call allowance does not match the plan")
        if self.implementation != engine_hashes():
            raise BatchError("Frozen engine code, prompts, taxonomy or schema changed")
        check_model_access(self.model_access, self.stage_engines)
        check_stage_models({stage: getattr(self.settings, stage) for stage in API_MODEL_STAGES}, self.model_access)
        self.manifest.verify()
        if self.grouping is not None:
            self.grouping.notes.verify()

    def model_runner(self, runner):
        """Fail unless API-mode keys are set; then the runner for this plan's model access.

        An injected runner is used as given. Without one, a plan with default
        access keeps the engine's CLI transport.
        """
        check_model_access(self.model_access, self.stage_engines, environment=True)
        return runner if runner is not None else model_access.runner_for(self.model_access, API_MODEL_STAGES)


def build_plan(
    job_id: str, manifest: FrozenManifest, *, settings: ExtractionSettings | None = None,
    grouping: GroupBinding | None = None, outputs: tuple[str, ...] = DEFAULT_OUTPUTS,
    grouping_calls: int = 0, access: model_access.ModelAccess | None = None,
) -> BatchPlan:
    """Freeze a verified plan. ``access`` from ``choose_model_access`` needs its API keys set."""
    options = settings if settings is not None else default_extraction_settings()
    reconcile_calls = reconcile_call_allowance(manifest, options)
    plan = BatchPlan(
        PLAN_VERSION, job_id, manifest, options, engine_hashes(), build_units(manifest, grouping), grouping,
        tuple(outputs), reconcile_calls, proposed_call_limit(manifest, grouping_calls, reconcile_calls, options.text_layout),
        "output-client",
    )
    frozen_access = freeze_model_access(access, plan.stage_engines)
    if frozen_access is not None:
        plan = replace(plan, model_access=frozen_access)
    plan.verify()
    return plan
