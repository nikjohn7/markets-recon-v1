"""Run-level orchestration: ingest -> LLM analyze -> validate/score -> assemble."""

from __future__ import annotations

import argparse
import functools
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from unicodedata import normalize

from marketsrecon.assemble import (
    FailureRecord,
    assemble_candidates,
    pdf_chunk_pages,
    validation_key,
    write_run_outputs,
)
from marketsrecon.confidence import (
    evidence_context,
    evidence_passes,
    find_text_quote,
)
from marketsrecon.ingest import (
    PARAGRAPH_TEXT_LAYOUT,
    TEXT_LAYOUTS,
    IngestedSource,
    Chunk,
    SourceRecord,
    TextLayout,
    create_snapshot,
    load_sources as load_source_csv,
)
from marketsrecon.llm import (
    CODEX_MODELS,
    DEFAULT_CODEX_MODEL,
    LLMParseError,
    call as llm_call,
    call_parsed,
    parse_arbitration,
    parse_groups,
    parse_quote_visual_verification,
    parse_single_json_object,
    parse_verdicts,
)
from marketsrecon import ingest, provenance, results as rc, sharedevidence
from marketsrecon.pagecheck import cited_pages
from marketsrecon.recording import (
    RecordingContext,
    RecordingError,
    VisualPdfRequest,
    atomic_json,
    jsonable,
    manifest_lines as recording_lines,
    model_attempt,
    require_context,
)
from marketsrecon.schemas import CandidateCall, CheckVerdict, QualifierOnly, SourceInfo
from marketsrecon.taxonomy import load_taxonomy
from marketsrecon.engine_settings import extract_json, resolve_engine_settings


from marketsrecon.resources import PROMPTS_DIR
ANALYZE_PROMPT = PROMPTS_DIR / "analyze_chunk.md"
DEFAULT_ANALYZE_CODEX_MODEL = "gpt-6.2-sol"
QUALIFIER_ANALYZE_PROMPT = PROMPTS_DIR / "analyze_qualifiers.md"
QUALIFIER_REVISED_ANALYZE_PROMPT = PROMPTS_DIR / "analyze_qualifiers_revised.md"
QUALIFIER_ANALYZE_PROMPTS = {
    "original": QUALIFIER_ANALYZE_PROMPT,
    "revised": QUALIFIER_REVISED_ANALYZE_PROMPT,
}
_QUALIFIER_ANALYZE_PROMPT_NAMES = frozenset(prompt.name for prompt in QUALIFIER_ANALYZE_PROMPTS.values())
BRAIN_PROMPT = PROMPTS_DIR / "brain.md"
CONVENTIONS_FILE = PROMPTS_DIR / "conventions.md"
CHECK_PROMPT = PROMPTS_DIR / "check_candidates.md"
ARBITER_PROMPT = PROMPTS_DIR / "arbitrate_conflict.md"
GROUPS_PROMPT = PROMPTS_DIR / "resolve_groups.md"
QUOTE_VISUAL_PROMPT = PROMPTS_DIR / "verify_quote_visual.md"
QUALIFIER_VISUAL_PROMPT = PROMPTS_DIR / "verify_qualifiers_visual.md"
QUALIFIER_VISUAL_PAGE_BUDGET = 5
_QUOTE_VISUAL_JUDGMENTS = frozenset({"present_verbatim", "present_paraphrase", "absent"})

# The chunk call can fail two ways worth catching per-chunk (so one bad chunk
# never sinks the whole run): unparseable/contract-breaking output after the
# repair retries, and a non-zero engine exit.
CHUNK_CALL_ERRORS = (LLMParseError, RuntimeError)


def _index_problems(indexes: list[int], count: int) -> str:
    """Describe how ``indexes`` differs from exactly one of each 0..count-1."""
    seen = set(indexes)
    problems = []
    missing = [i for i in range(count) if i not in seen]
    if missing:
        problems.append(f"missing {missing}")
    duplicates = sorted({i for i in indexes if indexes.count(i) > 1})
    if duplicates:
        problems.append(f"repeated {duplicates}")
    unknown = sorted(i for i in seen if not 0 <= i < count)
    if unknown:
        problems.append(f"not submitted {unknown}")
    return "; ".join(problems)


def _complete_checker_parser(candidate_count: int) -> Callable[[str], list[CheckVerdict]]:
    """``parse_verdicts`` that also requires one verdict per submitted candidate.

    An incomplete response raises ``ValueError``, so the call's normal repair
    runs. The record names ``parse_verdicts``: this check only rejects, and an
    accepted payload is exactly that parser's.
    """

    @functools.wraps(parse_verdicts)
    def parser(raw_response: str) -> list[CheckVerdict]:
        verdicts = parse_verdicts(raw_response)
        problems = _index_problems([verdict.index for verdict in verdicts], candidate_count)
        if problems:
            raise ValueError(f"checker response must give exactly one verdict for each candidate index "
                             f"0 to {candidate_count - 1}: {problems}")
        return verdicts

    return parser


def _complete_arbiter_parser(candidate_count: int) -> Callable[[str], tuple[int | None, str]]:
    """``parse_arbitration`` that also requires an explicit, submitted winner.

    ``winning_index`` must be present, either null or the index of a submitted
    candidate. An incomplete response raises ``ValueError``, so the call's
    normal repair runs. The record names ``parse_arbitration``: this check only
    rejects, and an accepted payload is exactly that parser's.
    """

    @functools.wraps(parse_arbitration)
    def parser(raw_response: str) -> tuple[int | None, str]:
        winning_index, reasoning = parse_arbitration(raw_response)
        if "winning_index" not in json.loads(extract_json(raw_response)):
            raise ValueError("arbiter response must include winning_index (a candidate index or null)")
        if winning_index is not None and winning_index >= candidate_count:
            raise ValueError(f"winning_index must be null or a submitted candidate index "
                             f"0 to {candidate_count - 1}")
        return winning_index, reasoning

    return parser


@dataclass(frozen=True, slots=True)
class _PdfQualifierQuote:
    chunk_id: str
    sub_asset_class: str
    view: str
    evidence_quote: str
    page: int

    @property
    def cited_pages(self) -> tuple[int, ...]:
        return (self.page,)

    @property
    def locator(self) -> str:
        return f"p.{self.page}"


QualifierVisualVerifier = Callable[[_PdfQualifierQuote, Path], str]
QualifierPageVerifier = Callable[[Path, int, tuple[str, ...]], dict[str, str]]


class QualifierScopeError(RecordingError):
    """A qualifier page check asked for a page outside its source's analyzed PDF scope.

    It derives from ``RecordingError`` so it stops the whole processing unit
    instead of degrading one optional page check.
    """


@dataclass(frozen=True, slots=True)
class _QualifierPageScope:
    """The PDF and physical pages a source's qualifier page checks may read."""

    pdf_path: Path
    selected_pages: frozenset[int]
    chunks: tuple[frozenset[int], ...]

    def require(self, pdf_path: Path, page: int) -> None:
        if pdf_path != self.pdf_path:
            raise QualifierScopeError("qualifier page check names a PDF other than the source's analyzed PDF")
        if page not in self.selected_pages:
            raise QualifierScopeError(f"qualifier page check for page {page} is outside the source's selected pages")
        if not any(page in pages for pages in self.chunks):
            raise QualifierScopeError(f"qualifier page check for page {page} is outside every analyzed chunk's pages")


@dataclass(frozen=True, slots=True)
class _PendingPdfQualifier:
    qualifier: rc.ValidatedQualifier
    pdf_path: Path
    pages: tuple[int, ...]

_PDF_WORD_WRAP = re.compile(r"(?<=[^\W\d_])[-\u00ad\u2010\u2011][ \t]*\r?\n[ \t]*(?=[^\W\d_])")
_PDF_TYPOGRAPHY = str.maketrans({
    "‘": "'", "’": "'", "“": '"', "”": '"', "\u00ad": None,
    "ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl", "ﬅ": "st", "ﬆ": "st",
    **dict.fromkeys("\u2010\u2011\u2012\u2013\u2014\u2015\u2212", "-"),
})
_PDF_AMOUNT_UNIT = r"(?:[%％]|bps?|basis points?|percent(?:age points?)?)"
_PDF_AMOUNT_TAIL = re.compile(rf"\d(?:\s*{_PDF_AMOUNT_UNIT})?$", re.IGNORECASE)
_PDF_RANGE_JOIN = r"(?:-|(?:to|through|up to)\b)"
_PDF_RANGE_TAIL = re.compile(rf"\d(?:\s*{_PDF_AMOUNT_UNIT})?\s*{_PDF_RANGE_JOIN}\s*$", re.IGNORECASE)
_PDF_RANGE_HEAD = re.compile(rf"\s*{_PDF_RANGE_JOIN}\s*(?:[+-]\s*)?[.,]?\d", re.IGNORECASE)
_PDF_UNIT_OR_DIGIT_GROUP = re.compile(rf"\s*{_PDF_AMOUNT_UNIT}(?!\w)|\s+\d{{3}}\b", re.IGNORECASE)


def run_pipeline(
    *,
    sources: list,
    run_id: str,
    engine: str,
    model: str | None = None,
    effort: str | None = None,
    checker_engine: str = "claude",
    checker_model: str | None = "claude-opus-5-5",
    checker_effort: str = "high",
    checker_context: bool = False,
    arbiter_engine: str = "claude",
    arbiter_model: str | None = "claude-sonnet-5-5",
    arbiter_effort: str = "high",
    group_notes_text: str | None = None,
    group_notes_path: str | None = None,
    resolved_group_map: Mapping[str, str] | None = None,
    grouper_engine: str = "codex",
    grouper_model: str | None = "gpt-6-luna",
    grouper_effort: str = "high",
    quote_visual_engine: str = "claude",
    quote_visual_model: str | None = "claude-haiku-5-5",
    quote_visual_effort: str = "high",
    evidence_gate: bool = True,
    evidence_engine: str = sharedevidence.DEFAULT_ENGINE,
    evidence_model: str | None = sharedevidence.DEFAULT_MODEL,
    evidence_effort: str = sharedevidence.DEFAULT_EFFORT,
    runner=None,
    context: RecordingContext | None = None,
    analyze_prompt: str | Path = ANALYZE_PROMPT,
    brain_text: str | None = None,
    conventions_text: str | None = None,
    text_layout: TextLayout | None = None,
    out_root: str | Path | None = None,
):
    """Ingest each source, analyze every chunk, then check, score, and assemble.

    Up to four LLM steps, each with its own engine/model/effort: analyze (the
    extraction workhorse), checker (second-reader verdicts per source batch),
    arbiter (conflict resolution, only called when views collide), and the
    group resolver (only when analyst group notes are supplied - translates
    free-text pairing notes into an explicit, saved grouping plan once, before
    any analysis).
    A pre-resolved group map applies the same reading and assembly rules.
    """
    if resolved_group_map is not None and group_notes_text:
        raise ValueError("Supply group notes or a resolved grouping")
    group_map = dict(resolved_group_map or {})
    if group_map:
        source_ids = {source.source_id for source in sources}
        if not group_map.keys() <= source_ids or any(
            not isinstance(group_id, str) or not group_id.strip() for group_id in group_map.values()
        ):
            raise ValueError("Resolved grouping has unknown sources or blank group IDs")
        if set(group_map.values()) & (source_ids - group_map.keys()):
            raise ValueError("Resolved group ID conflicts with a standalone source ID")
    if text_layout is not None and text_layout not in TEXT_LAYOUTS:
        raise ValueError(f"Unknown text layout: {text_layout!r}")
    snapshot_settings = {} if text_layout is None else {"text_layout": text_layout}
    effective_text_layout = ingest.DEFAULT_TEXT_LAYOUT if text_layout is None else text_layout

    # Captured before any model call, so a mid-run edit is not recorded as
    # having produced the whole run.
    run_provenance = provenance.collect()
    # A direct run_pipeline caller (e.g. a test) may leave a codex step's model
    # None; fill the default so run_config always states the model. The CLI has
    # already resolved these via resolve_engine_settings.
    if checker_engine == "codex" and checker_model is None:
        checker_model = DEFAULT_CODEX_MODEL
    if arbiter_engine == "codex" and arbiter_model is None:
        arbiter_model = DEFAULT_CODEX_MODEL
    if grouper_engine == "codex" and grouper_model is None:
        grouper_model = DEFAULT_CODEX_MODEL
    if quote_visual_engine == "codex" and quote_visual_model is None:
        quote_visual_model = DEFAULT_CODEX_MODEL
    if evidence_engine == "codex" and evidence_model is None:
        evidence_model = DEFAULT_CODEX_MODEL
    from marketsrecon import results as rc
    import hashlib
    brain = brain_text if brain_text is not None else _brain_text()
    conventions = conventions_text if conventions_text is not None else _conventions_text()
    qualifier_mode = Path(analyze_prompt).name in _QUALIFIER_ANALYZE_PROMPT_NAMES
    prompt_paths = [Path(analyze_prompt), CHECK_PROMPT, ARBITER_PROMPT, QUOTE_VISUAL_PROMPT]
    if group_notes_text:
        prompt_paths.append(GROUPS_PROMPT)
    if evidence_gate:
        prompt_paths.append(sharedevidence.SELECT_EVIDENCE_PROMPT)
    prompt_hashes = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in prompt_paths}
    prompt_hashes[BRAIN_PROMPT.name] = hashlib.sha256(brain.encode("utf-8")).hexdigest()
    prompt_hashes[CONVENTIONS_FILE.name] = hashlib.sha256(conventions.encode("utf-8")).hexdigest()
    if qualifier_mode:
        try:
            prompt_hashes[QUALIFIER_VISUAL_PROMPT.name] = hashlib.sha256(QUALIFIER_VISUAL_PROMPT.read_bytes()).hexdigest()
        except OSError:
            pass  # The optional visual check is unavailable.
    model_settings = [
        rc.ModelSetting("analyze", engine, model, effort),
        rc.ModelSetting("checker", checker_engine, checker_model, checker_effort),
        rc.ModelSetting("arbiter", arbiter_engine, arbiter_model, arbiter_effort),
        rc.ModelSetting("quote_visual", quote_visual_engine, quote_visual_model, quote_visual_effort),
    ]
    if evidence_gate:
        model_settings.append(rc.ModelSetting("shared_evidence", evidence_engine, evidence_model, evidence_effort))
    if group_notes_text:
        model_settings.append(rc.ModelSetting("grouper", grouper_engine, grouper_model, grouper_effort))
    dirty = run_provenance["dirty"]
    clean = None if dirty is None else not dirty
    tax_hash = run_provenance["files"][provenance.TAXONOMY_FILE]
    stage_models = {"extraction": {"analyze", "grouper"}, "validation": {"checker", "quote_visual"},
                    "assembly": {"arbiter"}, "shared_evidence": {"shared_evidence"}, "page_check": set()}
    stage_prompts = {"extraction": {Path(analyze_prompt).name, GROUPS_PROMPT.name, BRAIN_PROMPT.name, CONVENTIONS_FILE.name},
                     "validation": {CHECK_PROMPT.name, QUOTE_VISUAL_PROMPT.name, CONVENTIONS_FILE.name},
                     "assembly": {ARBITER_PROMPT.name, CONVENTIONS_FILE.name},
                     "shared_evidence": {sharedevidence.SELECT_EVIDENCE_PROMPT.name}, "page_check": set()}
    if qualifier_mode:
        stage_prompts["validation"].add(QUALIFIER_VISUAL_PROMPT.name)
    stage_processing = {}
    for stage, names in stage_models.items():
        models = tuple(setting for setting in model_settings if setting.stage in names)
        prompts = {name: digest for name, digest in prompt_hashes.items() if name in stage_prompts[stage]}
        layout = effective_text_layout if stage == "extraction" else None
        identifier = rc.processing_id(stage, run_provenance["commit"], clean,
                                      run_provenance["implementation"], tax_hash, prompts, models, layout)
        stage_processing[stage] = rc.ProcessingRef(identifier, stage, run_provenance["commit"], clean,
                                                    run_provenance["implementation"], tax_hash, prompts, models, layout)
    processing = stage_processing["extraction"]
    taxonomy = load_taxonomy()
    taxonomy_block = taxonomy.grouped_block()
    # Default paths (out_root absent) are exactly today's: work/<id> and runs/<id>.
    # An out_root reroots both under it: <out_root>/work/<id> and <out_root>/<id> -
    # so a production batch keeps all its artifacts out of the test/pilot trees.
    if out_root is not None:
        base = Path(out_root)
        work_dir = base / "work" / run_id
        run_dir = base / run_id
    else:
        work_dir = Path("work") / run_id
        run_dir = Path("runs") / run_id

    context = context or RecordingContext(run_id, work_dir / "model-records", "run")
    if context.run_id != run_id:
        raise ValueError("recording context run_id must match the pipeline run_id")

    grouping: dict[str, object] | None = None
    if group_notes_text:
        groups, group_warnings = _resolve_groups(
            sources,
            group_notes_text,
            engine=grouper_engine,
            model=grouper_model,
            effort=grouper_effort,
            runner=runner, context=context,
        )
        group_map = {
            source_id: group["group_id"] for group in groups for source_id in group["source_ids"]
        }
        grouping = {
            "notes_path": group_notes_path or "(inline)",
            "groups": groups,
            "warnings": group_warnings,
        }
        work_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / "groups.json").write_text(json.dumps(grouping, indent=2), encoding="utf-8")

    all_candidates: list[CandidateCall] = []
    from marketsrecon.source_producer import document_for_ingested
    source_documents = {}
    verdicts: dict[int, CheckVerdict] = {}
    checker_attempts = {}
    chunk_failures: list[FailureRecord] = []
    snapshots: dict[tuple[str, str], str] = {}
    page_counts: dict[str, int] = {}
    scrambled_pages: dict[str, set[int]] = {}
    ocr_pages: dict[str, set[int]] = {}
    visual_pages: dict[str, set[int]] = {}
    native_source_paths: dict[str, Path] = {}
    source_infos: dict[str, SourceInfo] = {}
    source_summaries: list[dict[str, object]] = []
    group_ledgers: dict[str, str] = {}
    qualifier_group_ledgers: dict[str, str] = {}
    validated_qualifiers: list[rc.ValidatedQualifier] = []
    quote_visual_stats = {
        "attempted": 0,
        "present_verbatim": 0,
        "present_paraphrase": 0,
        "absent": 0,
        "malformed": 0,
    }
    visual_attempts = {}
    quote_visual_verifier = _make_quote_visual_verifier(
        engine=quote_visual_engine,
        model=quote_visual_model,
        effort=quote_visual_effort,
        runner=runner, context=context,
        stats=quote_visual_stats,
        attempt_refs=visual_attempts,
    )

    for source in sources:
        source_infos[source.source_id] = SourceInfo(
            source_id=source.source_id,
            firm=source.firm,
            date=source.date,
            source=source.source,
            url=source.url,
            pdf_path=str(source.pdf_path) if source.pdf_path else "",
        )
        try:
            ingested = create_snapshot(source, work_dir, **snapshot_settings)
        except Exception as exc:
            message = _exception_summary(exc)
            chunk_failures.append(
                FailureRecord.from_chunk(
                    "ingest_error", message, source.source_id, "ingest"
                )
            )
            source_summaries.append(
                {
                    "source_id": source.source_id,
                    "source_type": source.source_type,
                    "page_count": None,
                    "chunk_count": 0,
                    "candidates": 0,
                    "visual_heavy": False,
                    "printed_pdf": False,
                    "scrambled_pages": [],
                    "ocr_pages": [],
                    "ocr_note": "",
                    "ingest_error": message,
                }
            )
            continue
        document = document_for_ingested(ingested, group_map.get(source.source_id))
        source_documents[source.source_id] = document
        snapshot_text = ingested.snapshot_text_path.read_text(encoding="utf-8")
        pdf_text = (
            ingested.pdf_snapshot_text_path.read_text(encoding="utf-8")
            if ingested.pdf_snapshot_text_path is not None
            else ""
        )
        pdf_page_spans = (
            _pdf_page_spans(
                pdf_text,
                _pdf_page_texts(ingested.pdf_native_path),
                frozenset(ingested.pdf_ocr_pages),
            )
            if ingested.pdf_native_path is not None
            and any(chunk.kind == "paired_pdf_pages" if chunk.kind else bool(pdf_chunk_pages(chunk.chunk_id))
                    for chunk in ingested.chunks)
            else None
        )
        pdf_chunk_texts: dict[str, str] = {}
        for chunk in ingested.chunks:
            chunk_pages = (chunk.pages if chunk.kind == "paired_pdf_pages" else
                           () if chunk.kind else pdf_chunk_pages(chunk.chunk_id))
            if not chunk_pages:
                snapshots[(source.source_id, chunk.chunk_id)] = snapshot_text
                continue
            # A paired-PDF chunk validates against the PDF only, keyed per chunk
            # (assemble.validation_key): its text, pages, page count and path.
            # The text is only the chunk's own pages - the pages the model was
            # given - so a quote found only on another page cannot pass.
            key = (source.source_id, chunk.chunk_id)
            pdf_chunk_texts[chunk.chunk_id] = _pdf_chunk_text(
                pdf_text, pdf_page_spans, chunk_pages
            )
            snapshots[key] = pdf_chunk_texts[chunk.chunk_id]
            page_counts[key] = ingested.pdf_page_count
            native_source_paths[key] = Path(ingested.pdf_native_path)
            visual_pages[key] = set(chunk_pages)
            if ingested.pdf_scrambled_pages:
                scrambled_pages[key] = set(ingested.pdf_scrambled_pages)
            if ingested.pdf_ocr_pages:
                ocr_pages[key] = set(ingested.pdf_ocr_pages)
        if ingested.page_count is not None:
            page_counts[source.source_id] = ingested.page_count
        native_source_paths[source.source_id] = Path(ingested.native_source_path)
        if ingested.scrambled_pages:
            scrambled_pages[source.source_id] = set(ingested.scrambled_pages)
        if ingested.ocr_pages:
            ocr_pages[source.source_id] = set(ingested.ocr_pages)
        source_visual_pages: set[int] = set()
        if (ingested.printed_pdf or ingested.visual_heavy) and ingested.page_count:
            source_visual_pages = set(range(1, ingested.page_count + 1))
            visual_pages[source.source_id] = source_visual_pages
        source_infos[source.source_id] = SourceInfo(
            source_id=source.source_id,
            firm=source.firm,
            # ingested.source, not source: create_snapshot fills a blank date
            # from the document itself (see ingest's document-date fallback).
            date=ingested.source.date,
            source=source.source,
            url=source.url,
            pdf_path=str(ingested.pdf_native_path) if ingested.pdf_native_path else "",
        )

        group_id = group_map.get(source.source_id)
        qualifier_page_verifier = None
        if QUALIFIER_VISUAL_PROMPT.name in prompt_hashes:
            qualifier_page_verifier = _make_qualifier_page_verifier(
                source.source_id, engine=quote_visual_engine, model=quote_visual_model,
                effort=quote_visual_effort, runner=runner, context=context, stats=quote_visual_stats,
                scope=_qualifier_page_scope(ingested),
            )
        candidates, failures = analyze_source(
            ingested,
            work_dir,
            taxonomy_block=taxonomy_block,
            brain_text=brain,
            conventions_text=conventions,
            engine=engine,
            model=model,
            effort=effort,
            runner=runner, context=context,
            analyze_prompt=analyze_prompt,
            initial_memory=group_ledgers.get(group_id, "") if group_id else "",
            document_version_id=document.document_version_id,
            document_record=document, processing_id=processing.processing_id,
            **({"validated_qualifiers": validated_qualifiers,
                "initial_extractor_memory": qualifier_group_ledgers.get(group_id, ""),
                "qualifier_page_verifier": qualifier_page_verifier}
               if qualifier_mode else {}),
        )
        # The source's rolling memory is complete once every chunk is analyzed;
        # it seeds the group ledger (grouped sources) and is handed to the
        # checker as whole-file context for this same source.
        memory_dir = work_dir / source.source_id
        checker_memory_name = "checker-memory.md" if qualifier_mode else "memory.md"
        source_memory = (memory_dir / checker_memory_name).read_text(encoding="utf-8")
        if group_id:
            companion_prefix = (
                "\n## Companion document already analyzed in this grouped source set\n"
                "Report this document's own stances normally - corroboration and\n"
                "conflicts across the set are resolved downstream; mark `conflict:\n"
                "true` where this document disagrees with the companion.\n\n"
            )
            group_ledgers[group_id] = companion_prefix + source_memory + "\n"
            if qualifier_mode:
                extractor_memory = (memory_dir / "memory.md").read_text(encoding="utf-8")
                qualifier_group_ledgers[group_id] = companion_prefix + extractor_memory + "\n"
        offset = len(all_candidates)
        all_candidates.extend(candidates)
        chunk_failures.extend(failures)
        if candidates:
            visual_unverified = _visual_unverified_candidate_indexes(
                candidates,
                snapshot_text=snapshot_text,
                visual_pages=source_visual_pages,
            )
            pdf_context = None
            if ingested.pdf_native_path is not None:
                visual_unverified |= _pdf_visual_unverified_candidate_indexes(
                    candidates, chunk_texts=pdf_chunk_texts, visual_pages=visual_pages
                )
                pdf_context = (
                    pdf_chunk_texts,
                    frozenset(ingested.pdf_scrambled_pages),
                    frozenset(ingested.pdf_ocr_pages),
                )
            source_verdicts, checker_failure = _check_candidates(
                source,
                candidates,
                memory_text=source_memory,
                conventions=conventions,
                engine=checker_engine,
                model=checker_model,
                effort=checker_effort,
                runner=runner, context=context, source_work_dir=Path(work_dir) / source.source_id,
                # A paired PDF is the page image the checker can open; only
                # `pdf:` candidates are routed to it (pdf_context).
                native_source_path=ingested.pdf_native_path or ingested.native_source_path,
                visual_unverified=visual_unverified,
                checker_context=checker_context,
                snapshot_text=snapshot_text,
                scrambled_pages=frozenset(scrambled_pages.get(source.source_id, set())),
                ocr_pages=frozenset(ocr_pages.get(source.source_id, set())),
                pdf_context=pdf_context,
                attempt_ref_sink=checker_attempts,
            )
            verdicts.update(
                {offset + local_index: verdict for local_index, verdict in source_verdicts.items()}
            )
            if checker_failure is not None:
                chunk_failures.append(checker_failure)
        source_summaries.append(
            {
                "source_id": source.source_id,
                "source_type": source.source_type,
                "page_count": ingested.page_count,
                "chunk_count": len(ingested.chunks),
                "candidates": len(candidates),
                "visual_heavy": ingested.visual_heavy,
                "printed_pdf": ingested.printed_pdf,
                "scrambled_pages": list(ingested.scrambled_pages),
                "ocr_pages": list(ingested.ocr_pages),
                "ocr_note": ingested.ocr_note,
                "pdf_chunk_count": sum(
                    (chunk.kind == "paired_pdf_pages" if chunk.kind else bool(pdf_chunk_pages(chunk.chunk_id)))
                    for chunk in ingested.chunks
                ),
                "flagged_pages": list(ingested.flagged_pages),
            }
        )

    arbiter = _make_arbiter(
        conventions,
        source_infos=source_infos,
        engine=arbiter_engine,
        model=arbiter_model,
        effort=arbiter_effort,
        runner=runner, context=context,
    )
    # Shared-evidence gate (src/sharedevidence.py): one passage cited for
    # several leaves keeps only the most compelling call(s). Judgment-tier model.
    shared_evidence_judge = (
        sharedevidence.make_judge(
            engine=evidence_engine, model=evidence_model, effort=evidence_effort, runner=runner, context=context
        )
        if evidence_gate
        else None
    )
    result = assemble_candidates(
        all_candidates,
        sources=source_infos,
        taxonomy=taxonomy,
        snapshots=snapshots,
        page_counts=page_counts,
        scrambled_pages=scrambled_pages,
        ocr_pages=ocr_pages,
        visual_pages=visual_pages,
        verdicts=verdicts,
        arbiter=arbiter,
        group_map=group_map or None,
        quote_visual_verifier=quote_visual_verifier,
        native_source_paths=native_source_paths,
        shared_evidence_judge=shared_evidence_judge,
        validated_qualifiers=tuple(dict.fromkeys(validated_qualifiers)),
        qualifier_sources={doc.document_version_id: doc.source_id for doc in source_documents.values()}
        if validated_qualifiers else None,
    )
    run_config = {
        "engine": engine,
        "model": model,
        "effort": effort,
        "checker": f"{checker_engine}/{checker_model}/{checker_effort}",
        "checker context": "on" if checker_context else "off",
        "arbiter": f"{arbiter_engine}/{arbiter_model}/{arbiter_effort}",
        "quote visual verifier": (
            f"{quote_visual_engine}/{quote_visual_model}/{quote_visual_effort}"
        ),
        "shared-evidence gate": (
            f"{evidence_engine}/{evidence_model}/{evidence_effort}" if evidence_gate else "off"
        ),
    }
    if text_layout is not None or effective_text_layout != PARAGRAPH_TEXT_LAYOUT:
        run_config["text layout"] = effective_text_layout
    if group_notes_text:
        run_config["grouper"] = f"{grouper_engine}/{grouper_model}/{grouper_effort}"
        run_config["group notes"] = group_notes_path or "(inline)"
    elif group_map:
        run_config["grouping"] = "pre-resolved"
    write_run_outputs(
        result,
        run_dir,
        sources=source_infos,
        source_summaries=source_summaries,
        chunk_failures=chunk_failures,
        run_config=run_config,
        grouping=grouping,
        quote_visual_stats=quote_visual_stats,
        provenance=run_provenance,
        source_record_inputs={"processing": processing, "documents": source_documents,
                              "candidates": all_candidates, "verdicts": verdicts,
                              "snapshots": snapshots, "page_counts": page_counts,
                              "stage_processing": stage_processing, "source_infos": source_infos,
                              "group_map": group_map,
                              "visual_attempts": visual_attempts, "checker_attempts": checker_attempts},
    )
    with (run_dir / "manifest.md").open("a", encoding="utf-8") as handle:
        handle.write("\n" + "\n".join(recording_lines(context)) + "\n")
    return result, chunk_failures, run_dir


def _exception_summary(exc: Exception) -> str:
    summary = f"{type(exc).__name__}: {exc}".strip()
    return summary[:300]


def analyze_source(
    ingested: IngestedSource,
    work_dir: str | Path,
    *,
    taxonomy_block: str,
    brain_text: str,
    conventions_text: str = "",
    engine: str,
    model: str | None = None,
    effort: str | None = None,
    runner=None,
    context: RecordingContext | None = None,
    analyze_prompt: str | Path = ANALYZE_PROMPT,
    initial_memory: str = "",
    document_version_id: str | None = None,
    document_record=None,
    processing_id: str | None = None,
    validated_qualifiers: list[rc.ValidatedQualifier] | None = None,
    initial_extractor_memory: str | None = None,
    qualifier_page_verifier: QualifierPageVerifier | None = None,
) -> tuple[list[CandidateCall], list[FailureRecord]]:
    """Analyze every chunk of one source with rolling memory between chunks.

    initial_memory seeds the rolling memory before the first chunk - used to
    carry a grouped companion document's ledger into this document's read.
    """
    source = ingested.source
    context = context or RecordingContext(Path(work_dir).name, Path(work_dir) / "model-records", "analyze")
    memory_path = Path(work_dir) / source.source_id / "memory.md"
    qualifier_mode = Path(analyze_prompt).name in _QUALIFIER_ANALYZE_PROMPT_NAMES
    extractor_seed = initial_memory if initial_extractor_memory is None else initial_extractor_memory
    memory_path.write_text(_memory_header(source) + extractor_seed, encoding="utf-8")
    checker_memory_path = memory_path.with_name("checker-memory.md") if qualifier_mode else None
    if checker_memory_path is not None:
        checker_memory_path.write_text(_memory_header(source) + initial_memory, encoding="utf-8")

    candidates: list[CandidateCall] = []
    from marketsrecon.source_producer import CandidateFactory, chunk_reference
    candidate_factory = CandidateFactory()
    failures: list[FailureRecord] = []
    qualifier_pdf_texts: dict[Path, list[str] | None] = {}
    document_qualifiers: list[rc.ValidatedQualifier] = []
    pending_pdf_qualifiers: list[_PendingPdfQualifier] = []
    for chunk_number, chunk in enumerate(ingested.chunks):
        visual_pdf = None
        if _reads_pdf_pages(ingested, chunk):
            pages = _chunk_pdf_pages(chunk)
            visual_pdf = VisualPdfRequest(Path(chunk.source_path), pages, bool(pages))
        template_vars = {
            "taxonomy": taxonomy_block,
            "brain_examples": brain_text,
            "conventions": conventions_text,
            "memory": memory_path.read_text(encoding="utf-8"),
            "chunk_content": _chunk_content(ingested, chunk),
        }
        inputs = {"source_id": source.source_id, "chunk_id": chunk.chunk_id}
        try:
            call_result = llm_call(
                analyze_prompt,
                inputs,
                engine=engine,
                model=model,
                effort=effort,
                runner=runner,
                template_vars=template_vars,
                **({"qualifier_mode": True} if qualifier_mode else {}),
                context=context.for_stage(
                    "analyze", source_id=source.source_id, chunk_id=chunk.chunk_id,
                    input_files=(Path(chunk.source_path),), visual_pdf=visual_pdf,
                ),
            )
        except RecordingError:
            raise
        except CHUNK_CALL_ERRORS as exc:
            reason = "json_parse_error" if isinstance(exc, LLMParseError) else "engine_error"
            failures.append(
                FailureRecord.from_chunk(reason, str(exc)[:300], source.source_id, chunk.chunk_id)
            )
            _append_memory(memory_path, chunk.chunk_id, f"({reason}; chunk skipped)", [])
            if checker_memory_path is not None:
                _append_memory(checker_memory_path, chunk.chunk_id, f"({reason}; chunk skipped)", [])
            continue

        atomic_json(
            memory_path.parent / "candidates" / f"chunk-{chunk_number}.json",
            {
                "chunk_id": chunk.chunk_id,
                "candidates": jsonable(call_result.candidates),
                "returned_payload": json.loads(extract_json(call_result.raw_response)),
                "raw_response": call_result.raw_response,
                "records": [str(p) for p in call_result.record_paths],
            },
        )

        # The source and chunk ids route evidence lookup and validation
        # (Markdown vs paired PDF), so they are the source and chunk actually
        # read, never the ids the model echoed. CandidateCall's paragraph_chunk
        # flag controls the evidence gate independently of prompt formatting.
        chunk_candidates = [
            replace(candidate, source_id=source.source_id, chunk_id=chunk.chunk_id,
                    chunk_kind=chunk.kind or None, chunk_pages=chunk.pages,
                    chunk_char_start=chunk.char_start, chunk_char_end=chunk.char_end,
                    paragraph_chunk=chunk.requires_current_text,
                    document_version_id=document_version_id, model_attempt=model_attempt(call_result.record_paths))
            for candidate in call_result.candidates
        ]
        if document_record is not None:
            assigned = []
            for candidate in chunk_candidates:
                record = candidate_factory.create(candidate, document_record, chunk_reference(candidate), processing_id)
                assigned.append(replace(candidate, candidate_id=record.candidate_id,
                                        candidate_occurrence=record.occurrence))
            chunk_candidates = assigned
        if qualifier_mode and validated_qualifiers is not None and document_record is not None:
            qualifiers, rejected = _validate_qualifiers(
                chunk, chunk_candidates, call_result.qualifier_only, document_record,
                visual_pdf=visual_pdf, pdf_texts=qualifier_pdf_texts,
                pending_pdf=pending_pdf_qualifiers,
            )
            document_qualifiers.extend(qualifiers)
            failures.extend(rejected)
        candidates.extend(chunk_candidates)
        _append_memory(memory_path, chunk.chunk_id, call_result.summary, chunk_candidates,
                       qualifier_mode=qualifier_mode)
        if checker_memory_path is not None:
            _append_memory(checker_memory_path, chunk.chunk_id, call_result.summary, chunk_candidates)

    if validated_qualifiers is not None:
        checked = _verify_pdf_qualifiers(pending_pdf_qualifiers, qualifier_page_verifier)
        validated_qualifiers.extend(checked.get(unit, unit) for unit in document_qualifiers)
    return candidates, failures


def _validate_qualifiers(
    chunk: Chunk,
    candidates: list[CandidateCall],
    qualifier_only: tuple[QualifierOnly, ...],
    document: rc.DocumentVersion,
    *,
    visual_pdf: VisualPdfRequest | None,
    pdf_texts: dict[Path, list[str] | None],
    verify_visual: QualifierVisualVerifier | None = None,
    pending_pdf: list[_PendingPdfQualifier] | None = None,
) -> tuple[list[rc.ValidatedQualifier], list[FailureRecord]]:
    """Match current text and collect PDF misses for document-wide visual checks.

    Saved trial audits also use this helper with the original single-quote callback.
    """
    entries = [
        (item.sub_asset_class, item.view, item.candidate_id, item.cited_pages, item.qualifiers)
        for item in candidates if item.qualifiers
    ]
    entries.extend((item.sub_asset_class, item.view, None, (), item.qualifiers) for item in qualifier_only)
    if not entries:
        return [], []
    if visual_pdf is not None:
        pdf_path = visual_pdf.pdf_path
        if pdf_path not in pdf_texts:
            pdf_texts[pdf_path] = _pdf_page_texts(pdf_path)
        all_pages = pdf_texts[pdf_path]
        page_text = {
            page: _pdf_qualifier_text_forms(all_pages[page - 1] if all_pages is not None else "")
            for page in visual_pdf.requested_pages
            if 1 <= page and (all_pages is None or page <= len(all_pages))
        }
        start = end = None
        pages = visual_pdf.requested_pages
    else:
        text = chunk.source_path.read_text(encoding="utf-8")
        match = re.fullmatch(r"char:(\d+)-(\d+)", chunk.chunk_id)
        if chunk.char_start is not None and chunk.char_end is not None:
            start, end = chunk.char_start, chunk.char_end
        elif match:
            start, end = int(match[1]), int(match[2])
        else:
            start, end = 0, len(text)
        current_text = text[start:end]
        pages = ()
    kind = chunk.kind or ("text_chars" if visual_pdf is None else
                         "paired_pdf_pages" if _paired_pdf_chunk(chunk) else "native_pdf_pages")
    ref = rc.ChunkRef(chunk.chunk_id, kind, pages, start, end)
    validated, failures = [], []
    for leaf, view, candidate_id, cited, proposals in entries:
        preferred = ()
        if visual_pdf is not None:
            preferred = tuple(dict.fromkeys(page for page in cited if page in pages))
            ordered_pages = sorted(page_text, key=lambda page: page not in preferred)
        for proposal in proposals:
            page = span = None
            if visual_pdf is None:
                pos = find_text_quote(current_text, proposal.quote)
                if pos >= 0:
                    span = rc.CharSpan(start + pos, start + pos + len(proposal.quote))
            else:
                page = _pdf_qualifier_page(
                    proposal.quote, leaf, view, chunk.chunk_id, pdf_path, ordered_pages, page_text,
                    verify_visual,
                )
            if page is None and span is None and (not pages or pending_pdf is None):
                failures.append(FailureRecord(
                    "qualifier_quote_not_found",
                    ("qualifier quote could not be verified on a requested PDF page" if visual_pdf is not None
                     else "qualifier quote could not be verified in the current source text"),
                    document.source_id, chunk.chunk_id, sub_asset_class=leaf, view=view,
                    evidence_quote=proposal.quote, rejected_qualifier=proposal,
                ))
                continue
            unit = rc.ValidatedQualifier(
                proposal.kind, proposal.quote, document.document_version_id, ref,
                "pdf" if visual_pdf is not None else "markdown", leaf, view,
                physical_page=page, char_span=span, target_candidate_id=candidate_id,
            )
            if pending_pdf is not None:
                status = "text_verified" if page is not None or span is not None else "not_independently_checked"
                unit = replace(unit, verification_status=status, attachment_status="not_independently_checked",
                               candidate_cited_pages=preferred)
                if visual_pdf is not None and page is None:
                    probe_pages = _pdf_qualifier_visual_pages(proposal.quote, ordered_pages, page_text)
                    pending_pdf.append(_PendingPdfQualifier(unit, pdf_path, probe_pages))
            validated.append(unit)
    return validated, failures


def _normalize_pdf_qualifier(text: str) -> str:
    return " ".join(normalize("NFC", text).translate(_PDF_TYPOGRAPHY).split())


def _pdf_qualifier_text_forms(text: str) -> tuple[str, ...]:
    # A wrap may split a real compound or insert a discretionary hyphen.
    return tuple(dict.fromkeys(_normalize_pdf_qualifier(form) for form in (
        _PDF_WORD_WRAP.sub("", text), _PDF_WORD_WRAP.sub("-", text),
    )))


def _pdf_qualifier_matches(text: str, quote: str) -> bool:
    """Require the printed words and full compounds, signed amounts and ranges."""
    start = find_text_quote(text, quote)
    while start >= 0:
        end = start + len(quote)
        before, after = text[:start], text[end:]
        cut_compound = (
            (quote[0].isalnum() and re.search(r"\w-$", before))
            or (quote[-1].isalnum() and re.match(r"-\w", after))
        )
        cut_amount = (
            (re.match(r"[+-]?[.,]?\d", quote) and (
                re.search(r"[+-]\s*$", before) or _PDF_RANGE_TAIL.search(before)
                or (re.match(r"\d{3}\b", quote) and re.search(r"\d\s+$", before))
            ))
            or (_PDF_AMOUNT_TAIL.search(quote) and _PDF_RANGE_HEAD.match(after))
            or (quote[-1].isdigit() and _PDF_UNIT_OR_DIGIT_GROUP.match(after))
            or (quote.endswith(("%", "％")) and after and after[0].isalnum())
        )
        if not cut_compound and not cut_amount:
            return True
        start = find_text_quote(text, quote, start + 1)
    return False


def _pdf_qualifier_page(
    quote: str,
    leaf: str,
    view: str,
    chunk_id: str,
    pdf_path: Path,
    ordered_pages: list[int],
    page_text: dict[int, tuple[str, ...]],
    verify_visual: QualifierVisualVerifier | None,
) -> int | None:
    quote_forms = _pdf_qualifier_text_forms(quote)
    for page in ordered_pages:
        if any(_pdf_qualifier_matches(text, form) for text in page_text[page] for form in quote_forms):
            return page

    if verify_visual is None:
        return None
    for page in _pdf_qualifier_visual_pages(quote, ordered_pages, page_text):
        request = _PdfQualifierQuote(chunk_id, leaf, view, quote, page)
        try:
            judgment = verify_visual(request, pdf_path)
        except RecordingError:
            raise
        except Exception:
            continue
        if judgment == "present_verbatim":
            return page
    return None


def _pdf_qualifier_visual_pages(
    quote: str, ordered_pages: list[int], page_text: dict[int, tuple[str, ...]],
) -> tuple[int, ...]:
    forms = _pdf_qualifier_text_forms(quote)
    if not any(forms) or "..." in quote or "…" in quote:
        return ()
    # Text already established that this substring clips a word or amount.
    return tuple(page for page in ordered_pages
                 if not any(form and form in text for text in page_text[page] for form in forms))


def _verify_pdf_qualifiers(
    pending: list[_PendingPdfQualifier], verify: QualifierPageVerifier | None,
    *, page_budget: int = QUALIFIER_VISUAL_PAGE_BUDGET,
) -> dict[rc.ValidatedQualifier, rc.ValidatedQualifier]:
    """Read each physical page at most once, prioritizing cited pages.

    A shared read can also answer another quote's fallback. Its outcome is used
    only after the quote's eligible cited pages have been tried.
    """
    if verify is None:
        return {}
    batches: dict[tuple[Path, int], list[_PendingPdfQualifier]] = {}
    cited_pages = set()
    for entry in pending:
        for page in entry.pages:
            key = entry.pdf_path, page
            batches.setdefault(key, []).append(entry)
            if page in entry.qualifier.candidate_cited_pages:
                cited_pages.add(key)

    checked: dict[rc.ValidatedQualifier, rc.ValidatedQualifier] = {}
    confirmed_priority: dict[rc.ValidatedQualifier, int] = {}
    attempted = set()
    for key in sorted(batches, key=lambda key: key not in cited_pages):
        if len(attempted) >= page_budget:
            break
        path, page = key
        active = []
        for entry in batches[key]:
            priority = entry.pages.index(page)
            if priority < confirmed_priority.get(entry.qualifier, len(entry.pages)):
                active.append((entry.qualifier, priority))
        if not active:
            continue
        quotes = tuple(dict.fromkeys(unit.quote for unit, _ in active))
        attempted.add(key)
        try:
            judgments = verify(path, page, quotes)
        except RecordingError as exc:
            # A transport stop, a refused call reservation (authorization or
            # call limit) or a scope violation stops the unit, so a resume
            # redoes it. Only a plain recording failure ends the optional
            # checks: no further visual request can be safely recorded.
            if type(exc) is not RecordingError:
                raise
            break
        except Exception:
            continue
        if not isinstance(judgments, dict):
            continue
        for unit, priority in active:
            judgment = judgments.get(unit.quote)
            if judgment == "present_verbatim":
                confirmed_priority[unit] = priority
                checked[unit] = replace(unit, physical_page=page, verification_status="visual_verified")
            elif judgment in ("absent", "present_paraphrase") and unit not in confirmed_priority:
                checked[unit] = replace(unit, verification_status="not_verified")

    for entry in pending:
        unit = entry.qualifier
        choice = checked.get(unit)
        if (choice is not None and choice.physical_page is not None and unit.candidate_cited_pages
                and choice.physical_page not in unit.candidate_cited_pages):
            required = {(entry.pdf_path, page) for page in entry.pages if page in unit.candidate_cited_pages}
            if not required <= attempted:
                checked.pop(unit, None)
    return checked


def _check_candidates(
    source,
    candidates: list[CandidateCall],
    *,
    memory_text: str = "",
    conventions: str = "",
    engine: str,
    model: str | None,
    effort: str | None,
    runner=None,
    context: RecordingContext | None = None,
    source_work_dir: Path | None = None,
    native_source_path: str | Path | None = None,
    visual_unverified: set[int] | None = None,
    checker_context: bool = False,
    snapshot_text: str = "",
    scrambled_pages: frozenset[int] = frozenset(),
    ocr_pages: frozenset[int] = frozenset(),
    pdf_context: tuple[dict[str, str], frozenset[int], frozenset[int]] | None = None,
    attempt_ref_sink: dict[str, tuple[str, int] | None] | None = None,
) -> tuple[dict[int, CheckVerdict], FailureRecord | None]:
    """One second-reader call for all of a source's candidates.

    Returns {local candidate index: verdict}. A failed checker call returns no
    verdicts plus a failure record - candidates then proceed capped and
    flagged for review, never silently promoted.

    memory_text is the source's complete rolling memory (the same ledger built
    during analyze). It is injected as whole-file context so the checker can see
    whether a candidate is corroborated or contradicted elsewhere in the file -
    but it never relaxes the per-candidate evidence bar (the prompt says so).

    When checker_context is on, each candidate is deterministically routed
    (src/confidence.evidence_context) to either a text context window
    (`evidence_context`) or a visual fallback (`context_unreliable: true`,
    reusing native_source_path + the cited page). Routing never fails a run or
    blocks a candidate.

    pdf_context is ({`pdf:` chunk id: that chunk's PDF page text}, scrambled
    pages, OCR pages) for a Markdown source
    with a paired PDF: `pdf:` candidates are routed on it with the PDF page
    image, Markdown candidates on the Markdown text with no page image.
    """
    context = require_context(context).for_stage(
        "checker", source_id=source.source_id, chunk_id=None,
        upstream_lineage=(source.source_id,),
        input_files=(Path(native_source_path),) if native_source_path else (),
        visual_pdf=None,
    )
    native_pdf = _native_pdf_path(native_source_path)
    inputs = {
        "source_id": source.source_id,
        "firm": source.firm,
        "source_title": source.source,
        "native_source_path": str(native_source_path) if native_source_path else "",
        "candidates": [
            {
                "index": index,
                "sub_asset_raw": candidate.sub_asset_raw,
                "sub_asset_class": candidate.sub_asset_class,
                "view": candidate.view,
                "call_language": candidate.call_language,
                "evidence_kind": candidate.evidence_kind,
                "evidence_quote": candidate.evidence_quote,
                "locator": candidate.locator,
                "reasoning": candidate.reasoning,
                "basis": candidate.basis,
                "text_unverifiable_visual": index in (visual_unverified or set()),
                **_candidate_context_fields(
                    candidate,
                    enabled=checker_context,
                    snapshot_text=snapshot_text,
                    scrambled_pages=scrambled_pages,
                    ocr_pages=ocr_pages,
                    native_pdf_available=native_pdf is not None,
                    pdf_context=pdf_context,
                ),
            }
            for index, candidate in enumerate(candidates)
        ],
    }
    if native_pdf is not None:
        visual_scopes = [
            candidate.cited_pages
            for candidate, fields in zip(candidates, inputs["candidates"])
            if fields["text_unverifiable_visual"] or fields.get("context_unreliable")
        ]
        if visual_scopes:
            pages = tuple(dict.fromkeys(page for scope in visual_scopes for page in scope))
            context = replace(context, visual_pdf=VisualPdfRequest(native_pdf, pages, all(visual_scopes)))
    try:
        result = call_parsed(
            CHECK_PROMPT,
            inputs,
            engine=engine,
            model=model,
            effort=effort,
            runner=runner,
            template_vars={"conventions": conventions, "memory": memory_text},
            parser=_complete_checker_parser(len(candidates)), context=context,
        )
    except RecordingError:
        raise
    except CHUNK_CALL_ERRORS as exc:
        if attempt_ref_sink is not None:
            attempt_ref_sink[source.source_id] = model_attempt(getattr(exc, "record_paths", ()))
        failure = FailureRecord.from_chunk(
            "checker_error", str(exc)[:300], source.source_id, "checker"
        )
        return {}, failure
    if attempt_ref_sink is not None:
        attempt_ref_sink[source.source_id] = model_attempt(result.record_paths)
    atomic_json(
        (source_work_dir or context.record_dir.parent / source.source_id) / "checker-verdicts.json",
        {
            "verdicts": jsonable(result.payload),
            "raw_response": result.raw_response,
            "records": [str(p) for p in result.record_paths],
        },
    )
    verdict_map = {
        verdict.index: replace(verdict, model_attempt=model_attempt(result.record_paths))
        for verdict in result.payload
        if 0 <= verdict.index < len(candidates)
    }
    return verdict_map, None


def _visual_unverified_candidate_indexes(
    candidates: list[CandidateCall],
    *,
    snapshot_text: str,
    visual_pages: set[int],
) -> set[int]:
    if not visual_pages:
        return set()
    indexes: set[int] = set()
    pages = frozenset(visual_pages)
    for index, candidate in enumerate(candidates):
        check = evidence_passes(candidate, snapshot_text, visual_pages=pages)
        if check.visual_unverified_by_text:
            indexes.add(index)
    return indexes


def _pdf_visual_unverified_candidate_indexes(
    candidates: list[CandidateCall],
    *,
    chunk_texts: dict[str, str],
    visual_pages: dict,
) -> set[int]:
    """Indexes of `pdf:` candidates whose table/visual evidence only the page
    image can verify (their chunk's pages, against that chunk's PDF text)."""
    indexes: set[int] = set()
    for index, candidate in enumerate(candidates):
        if not (candidate.chunk_kind == "paired_pdf_pages" if candidate.chunk_kind is not None
                else bool(pdf_chunk_pages(candidate.chunk_id))):
            continue
        pages = set(visual_pages.get(validation_key(candidate), ()))
        if _visual_unverified_candidate_indexes(
            [candidate],
            snapshot_text=chunk_texts.get(candidate.chunk_id, ""),
            visual_pages=pages,
        ):
            indexes.add(index)
    return indexes


def _pdf_page_texts(pdf_path: str | Path | None) -> list[str] | None:
    """Read physical-page text using the same PDF extraction as ingest."""
    if pdf_path is None:
        return None
    try:
        import pdfplumber

        with pdfplumber.open(pdf_path) as pdf:
            return [page.extract_text() or "" for page in pdf.pages]
    except Exception:
        return None


_PDF_PAGE_JOIN = "\n\n"  # ingest._extract_pdf_text joins page texts with this


def _pdf_page_spans(
    pdf_text: str,
    page_texts: list[str] | None,
    ocr_pages: frozenset[int],
) -> dict[int, tuple[int, int]] | None:
    """Map page number -> (start, end) offsets of that page in the PDF snapshot.

    The snapshot is the page texts joined by _PDF_PAGE_JOIN, except that an
    OCR page may carry its OCR text instead; a run of consecutive OCR pages is
    therefore bounded by its non-OCR neighbours and every page in the run gets
    the run's whole span. None when the snapshot does not line up with the
    page texts (callers then fall back to the whole PDF text).
    """
    if not page_texts:
        return None
    spans: dict[int, tuple[int, int]] = {}
    cursor = 0
    pending: list[int] = []
    pending_start = 0
    for page_number, page_text in enumerate(page_texts, start=1):
        if page_number in ocr_pages:
            if not pending:
                pending_start = cursor
            pending.append(page_number)
            continue
        if pending:
            boundary = pdf_text.find(_PDF_PAGE_JOIN + page_text, pending_start)
            if boundary < 0:
                return None
            spans.update((page, (pending_start, boundary)) for page in pending)
            pending = []
            cursor = boundary + len(_PDF_PAGE_JOIN)
        if not pdf_text.startswith(page_text, cursor):
            return None
        spans[page_number] = (cursor, cursor + len(page_text))
        cursor += len(page_text) + len(_PDF_PAGE_JOIN)
    if pending:
        spans.update((page, (pending_start, len(pdf_text))) for page in pending)
    elif cursor - len(_PDF_PAGE_JOIN) != len(pdf_text):
        return None
    return spans


def _pdf_chunk_text(
    pdf_text: str,
    page_spans: dict[int, tuple[int, int]] | None,
    chunk_pages: tuple[int, ...],
) -> str:
    """The PDF snapshot text of a `pdf:` chunk's own pages. Falls back to the
    whole PDF text only when the page boundaries cannot be recovered."""
    if page_spans is None or any(page not in page_spans for page in chunk_pages):
        return pdf_text
    start = min(page_spans[page][0] for page in chunk_pages)
    end = max(page_spans[page][1] for page in chunk_pages)
    return pdf_text[start:end]


def _candidate_context_fields(
    candidate: CandidateCall,
    *,
    pdf_context: tuple[dict[str, str], frozenset[int], frozenset[int]] | None,
    native_pdf_available: bool,
    **fields,
) -> dict[str, object]:
    """_context_fields on the candidate's own route when a paired PDF is in play."""
    if pdf_context is None:
        return _context_fields(candidate, native_pdf_available=native_pdf_available, **fields)
    if pdf_chunk_pages(candidate.chunk_id):
        chunk_texts, scrambled, ocr = pdf_context
        fields.update(
            snapshot_text=chunk_texts.get(candidate.chunk_id, ""),
            scrambled_pages=scrambled,
            ocr_pages=ocr,
        )
        return _context_fields(candidate, native_pdf_available=native_pdf_available, **fields)
    return _context_fields(candidate, native_pdf_available=False, **fields)


def _native_pdf_path(native_source_path: str | Path | None) -> Path | None:
    """The native source path when it is a PDF a checker can open a page image
    from, else None (a visual fallback needs a page image)."""
    if native_source_path is None:
        return None
    path = Path(native_source_path)
    return path if path.suffix.lower() == ".pdf" else None


def _context_fields(
    candidate: CandidateCall,
    *,
    enabled: bool,
    snapshot_text: str,
    scrambled_pages: frozenset[int],
    ocr_pages: frozenset[int],
    native_pdf_available: bool,
) -> dict[str, object]:
    """The candidate's evidence-context fields for the checker input.

    Empty (no fields) unless --checker-context is on. A CLEAN route adds
    `evidence_context` (the text window); a DEGRADED route adds
    `context_unreliable: true` - but only when there is a PDF page image to open
    (native PDF present and a cited page), otherwise nothing is attached and the
    candidate is judged exactly as today. Never raises."""
    if not enabled:
        return {}
    context = evidence_context(
        candidate,
        snapshot_text,
        scrambled_pages=scrambled_pages,
        ocr_pages=ocr_pages,
    )
    if context.route == "clean" and context.text:
        return {"evidence_context": context.text}
    if context.route == "degraded" and native_pdf_available and context.cited_page is not None:
        return {"context_unreliable": True}
    return {}


def _make_arbiter(
    conventions_text: str,
    *,
    source_infos: dict[str, SourceInfo] | None = None,
    engine: str,
    model: str | None,
    effort: str | None,
    runner=None,
    context: RecordingContext | None = None,
):
    """Build the conflict arbiter callable handed to assemble_candidates.

    The arbiter sees the conflicting candidates' evidence (not their
    deterministic confidence, which must not anchor it) plus the house
    conventions, and must name a winner or return null (-> unresolved).
    Per-candidate source_id is included because a conflict group can span the
    documents of an analyst-grouped source set.
    """

    context = require_context(context)
    attempts = {}

    def arbiter(group) -> tuple[int | None, str]:
        call_context = context.for_stage("arbiter", source_id=None, chunk_id=None,
            upstream_lineage=tuple(sorted({item.candidate.source_id for item in group})))
        first = group[0].candidate
        inputs = {
            "source_id": first.source_id,
            "sub_asset_class": first.sub_asset_class,
            "candidates": [
                {
                    "index": index,
                    "source_id": item.candidate.source_id,
                    "source_title": (source_infos[item.candidate.source_id].source if source_infos and item.candidate.source_id in source_infos else ""),
                    "view": item.candidate.view,
                    "call_language": item.candidate.call_language,
                    "evidence_kind": item.candidate.evidence_kind,
                    "evidence_quote": item.candidate.evidence_quote,
                    "locator": item.candidate.locator,
                    "reasoning": item.candidate.reasoning,
                }
                for index, item in enumerate(group)
            ],
        }
        try:
            result = call_parsed(
                ARBITER_PROMPT,
                inputs,
                engine=engine,
                model=model,
                effort=effort,
                runner=runner,
                template_vars={"conventions": conventions_text},
                parser=_complete_arbiter_parser(len(group)), context=call_context,
            )
        except RecordingError:
            raise
        except CHUNK_CALL_ERRORS as exc:
            attempts[tuple(id(item.candidate) for item in group)] = model_attempt(getattr(exc, "record_paths", ()))
            return None, f"arbiter error: {str(exc)[:200]}"
        attempts[tuple(id(item.candidate) for item in group)] = model_attempt(result.record_paths)
        return result.payload

    arbiter.attempts = attempts
    return arbiter


def _chunk_pdf_pages(chunk: Chunk) -> tuple[int, ...]:
    """The physical PDF pages a page-reading chunk asks the model to read."""
    return chunk.pages or tuple(page for page in cited_pages(chunk.locator) if page >= 1)


def _qualifier_page_scope(ingested: IngestedSource) -> _QualifierPageScope:
    """A paired PDF's selected pages are its inventory selection; a PDF read whole selects every page."""
    if ingested.pdf_native_path is not None:
        pdf_path, selected = Path(ingested.pdf_native_path), frozenset(ingested.flagged_pages)
    else:
        pdf_path = Path(ingested.native_source_path)
        selected = frozenset(range(1, (ingested.page_count or 0) + 1))
    chunks = tuple(frozenset(_chunk_pdf_pages(chunk)) for chunk in ingested.chunks
                   if _reads_pdf_pages(ingested, chunk) and Path(chunk.source_path) == pdf_path)
    return _QualifierPageScope(pdf_path, selected, chunks)


def _make_qualifier_page_verifier(
    source_id: str, *, engine: str, model: str | None, effort: str | None,
    runner, context: RecordingContext, stats: dict[str, int], scope: _QualifierPageScope | None = None,
) -> QualifierPageVerifier:
    def verify(pdf_path: Path, page: int, quotes: tuple[str, ...]) -> dict[str, str]:
        if scope is not None:
            scope.require(pdf_path, page)
        inputs = {"native_source_path": str(pdf_path), "physical_page": page,
                  "quotes": [{"quote_id": i, "quote": quote} for i, quote in enumerate(quotes)]}

        def parse(raw_response: str) -> dict[str, str]:
            payload = parse_single_json_object(raw_response)
            if not isinstance(payload, dict) or set(payload) != {"judgments"} or not isinstance(payload["judgments"], list):
                raise ValueError("expected a list of qualifier quote judgments")
            judgments = {}
            for item in payload["judgments"]:
                if not isinstance(item, dict) or set(item) != {"quote_id", "judgment"}:
                    raise ValueError("invalid qualifier quote judgment")
                index, judgment = item["quote_id"], item["judgment"]
                if (type(index) is not int or not 0 <= index < len(quotes) or quotes[index] in judgments
                        or not isinstance(judgment, str) or judgment not in _QUOTE_VISUAL_JUDGMENTS):
                    raise ValueError("unknown or repeated qualifier quote judgment")
                judgments[quotes[index]] = judgment
            return judgments

        call_context = context.for_stage(
            "visual_verifier", source_id=source_id, chunk_id=f"qualifiers:p{page}",
            input_files=(pdf_path,), visual_pdf=VisualPdfRequest(pdf_path, (page,), True),
        )
        stats["qualifier_page_attempts"] = stats.get("qualifier_page_attempts", 0) + 1
        # Each page is checked at most once: an invalid or rate-limited answer
        # fails this page's check without a repair or a retry.
        return call_parsed(
            QUALIFIER_VISUAL_PROMPT, inputs, engine=engine, model=model, effort=effort, runner=runner,
            parser=parse, context=call_context, max_repair_attempts=0, rate_limit_retries=0,
        ).payload

    return verify


def _make_quote_visual_verifier(
    *,
    engine: str,
    model: str | None,
    effort: str | None,
    runner=None,
    context: RecordingContext | None = None,
    stats: dict[str, int] | None = None,
    attempt_refs: dict[int, tuple[str, int] | None] | None = None,
):
    """Build the tier-3 categorical quote verifier.

    The verifier is called only after deterministic quote checks fail. It fails
    closed: non-PDF sources, malformed JSON, parser failures, and engine errors
    all return a non-keeping judgment rather than crashing assembly.
    """

    context = require_context(context)

    def verifier(
        candidate: CandidateCall | _PdfQualifierQuote, source: SourceInfo, native_source_path: Path | None
    ) -> str:
        if stats is not None:
            stats["attempted"] = stats.get("attempted", 0) + 1
        if native_source_path is None or native_source_path.suffix.lower() != ".pdf":
            if stats is not None:
                stats["absent"] = stats.get("absent", 0) + 1
            return "absent"
        call_context = context.for_stage(
            "visual_verifier", source_id=source.source_id, chunk_id=candidate.chunk_id,
            input_files=(native_source_path,),
            visual_pdf=VisualPdfRequest(native_source_path, candidate.cited_pages, bool(candidate.cited_pages)),
        )
        inputs = {
            "source_id": source.source_id,
            "firm": source.firm,
            "source_title": source.source,
            "native_source_path": str(native_source_path),
            "locator": candidate.locator,
            "evidence_quote": candidate.evidence_quote,
            "sub_asset_class": candidate.sub_asset_class,
            "view": candidate.view,
        }
        try:
            result = call_parsed(
                QUOTE_VISUAL_PROMPT,
                inputs,
                engine=engine,
                model=model,
                effort=effort,
                runner=runner,
                parser=parse_quote_visual_verification, context=call_context,
            )
        except RecordingError:
            raise
        except CHUNK_CALL_ERRORS as exc:
            if attempt_refs is not None and isinstance(candidate, CandidateCall):
                attempt_refs[id(candidate)] = model_attempt(getattr(exc, "record_paths", ()))
            if stats is not None:
                stats["malformed"] = stats.get("malformed", 0) + 1
            return "malformed"
        if attempt_refs is not None and isinstance(candidate, CandidateCall):
            attempt_refs[id(candidate)] = model_attempt(result.record_paths)
        judgment = result.payload
        if stats is not None:
            stats[judgment] = stats.get(judgment, 0) + 1
        return judgment

    return verifier


def group_resolver_inputs(sources: list[SourceRecord]) -> dict:
    """Project the ordered source fields that the notes resolver receives."""
    return {
        "sources": [
            {"source_id": source.source_id, "firm": source.firm,
             "title": source.source, "date": source.date}
            for source in sources
        ],
    }


def parse_batch_groups(raw_response: str) -> tuple[list[tuple[list[str], str]], list[str]]:
    return parse_groups(raw_response, strict=True)


def _resolve_groups(
    sources,
    notes_text: str,
    *,
    engine: str,
    model: str | None,
    effort: str | None,
    runner=None,
    context: RecordingContext | None = None,
    batch_mode: bool = False,
) -> tuple[list[dict[str, object]], list[str]]:
    """Resolve free-text analyst group notes into an explicit grouping plan.

    The LLM only translates note lines into source_ids from this run; every
    deterministic guard (unknown ids, overlapping groups, notes resolving to
    fewer than two sources) lands in warnings so the manifest shows exactly
    what was and wasn't grouped. Standalone runs can continue ungrouped on
    resolver failure. Batch mode uses one attempt and propagates failures.
    """
    call_context = require_context(context).for_stage("group_resolver", source_id=None, chunk_id=None,
        upstream_lineage=tuple(source.source_id for source in sources))
    try:
        result = call_parsed(
            GROUPS_PROMPT,
            group_resolver_inputs(sources),
            engine=engine,
            model=model,
            effort=effort,
            runner=runner,
            template_vars={"group_notes": notes_text},
            parser=parse_batch_groups if batch_mode else parse_groups, context=call_context,
            **({"max_repair_attempts": 0} if batch_mode else {}),
        )
    except RecordingError:
        raise
    except CHUNK_CALL_ERRORS as exc:
        if batch_mode:
            raise
        return [], [f"group-notes resolution failed; run proceeds ungrouped: {str(exc)[:200]}"]

    return group_resolution(result.payload, {source.source_id for source in sources})


def group_resolution(
    payload: tuple[list[tuple[list[str], str]], list[str]], known: set[str],
) -> tuple[list[dict[str, object]], list[str]]:
    """Apply the resolver's membership checks to a parsed response."""
    raw_groups, unmatched = payload
    warnings = [f"unmatched note: {line}" for line in unmatched]
    groups: list[dict[str, object]] = []
    grouped_ids: set[str] = set()
    for member_ids, note in raw_groups:
        unknown = [member for member in member_ids if member not in known]
        overlap = [member for member in member_ids if member in grouped_ids]
        members = [
            member for member in member_ids if member in known and member not in grouped_ids
        ]
        if unknown:
            warnings.append(f"dropped unknown source ids {unknown} from note: {note}")
        if overlap:
            warnings.append(f"source(s) {overlap} already grouped; dropped from note: {note}")
        if len(members) < 2:
            warnings.append(f"note did not resolve to two run sources; ignored: {note}")
            continue
        grouped_ids.update(members)
        groups.append(
            {"group_id": f"group-{len(groups) + 1}", "source_ids": members, "note": note}
        )
    return groups, warnings


def _paired_pdf_chunk(chunk: Chunk) -> bool:
    return chunk.kind == "paired_pdf_pages" if chunk.kind else bool(pdf_chunk_pages(chunk.chunk_id))


def _reads_pdf_pages(ingested: IngestedSource, chunk: Chunk) -> bool:
    return ingested.source.source_type == "pdf" or ingested.printed_pdf or _paired_pdf_chunk(chunk)


def _chunk_content(ingested: IngestedSource, chunk: Chunk) -> str:
    """Render the chunk the model must read: native PDF pages, or HTML text."""
    if _reads_pdf_pages(ingested, chunk):
        pages = chunk.locator.replace("p.", "")
        capture_note = (
            f"(This PDF is a print-to-PDF capture of the web page at "
            f"{ingested.source.resolved_url}; use its page numbers as locators.)\n\n"
            if ingested.printed_pdf
            else ""
        )
        if _paired_pdf_chunk(chunk):
            capture_note = (
                "(These pages were flagged because the Markdown conversion of this "
                "document may have lost their graphics: report the house ratings "
                "and allocations the charts, grids and tables show; describe "
                "analytical-input charts in your summary. Calls already taken from the text are "
                "merged downstream.)\n\n"
            )
        return (
            f"This chunk is pages {pages} of the PDF file at:\n"
            f"`{chunk.source_path}`\n\n"
            f"{capture_note}"
            "Open and read those pages as rendered pages - view them so you see "
            "tables, positioning/view grids, arrows, and dial gauges as printed, not "
            "only the extracted text. Cite what you actually see on the page."
        )
    text = _paragraph_chunk_content(chunk) if chunk.paragraph_chunk else _html_chunk_text(chunk)
    origin = ingested.source.resolved_url or ingested.native_source_path.name
    conversion_note = (
        "This text is a Markdown conversion of the document, rendered to plain "
        "text: charts, positioning grids, dots, arrows and other graphics may be "
        "missing, and multi-column pages may be interleaved. Never infer a view "
        "from a visual you cannot see in the text.\n"
        if ingested.source.source_type == "md"
        else ""
    )
    return (
        f"This chunk is the extracted text below "
        f"(locator {chunk.locator}, from {origin}).\n"
        f"{conversion_note}"
        "If the text references a chart, figure, or infographic you cannot see, "
        "say so in your summary rather than guessing its contents.\n\n"
        "-----\n"
        f"{text}\n"
        "-----"
    )


def _html_chunk_text(chunk: Chunk) -> str:
    text = Path(chunk.source_path).read_text(encoding="utf-8")
    match = re.fullmatch(r"char:(\d+)-(\d+)", chunk.chunk_id)
    if match:
        return text[int(match.group(1)) : int(match.group(2))]
    return text


def _paragraph_chunk_content(chunk: Chunk) -> str:
    """Label supplemental text separately from the source range under analysis."""
    snapshot = chunk.source_path.read_text(encoding="utf-8")
    parts = []
    if chunk.heading_spans:
        headings = "\n".join(snapshot[start:end] for start, end in chunk.heading_spans)
        parts.append(f"### Governing headings (context only)\n{headings}")
    if chunk.carry_span is not None:
        start, end = chunk.carry_span
        parts.append(f"### Previous paragraph (context only)\n{snapshot[start:end]}")
    parts.append(
        f"### Current chunk (new evidence)\n{snapshot[chunk.char_start:chunk.char_end]}"
    )
    return "\n\n".join(parts)


def _memory_header(source: SourceRecord) -> str:
    return f"# {source.firm} - {source.source}  ({source.source_id})\n"


def _append_memory(
    memory_path: Path,
    chunk_id: str,
    summary: str,
    candidates: list[CandidateCall],
    *,
    qualifier_mode: bool = False,
) -> None:
    def item(candidate: CandidateCall) -> str:
        label = f"{candidate.sub_asset_class}={candidate.view}[{candidate.locator}]"
        if qualifier_mode and (candidate.scope or candidate.horizon or candidate.qualifiers):
            label += (f" (scope={candidate.scope or 'none'}, horizon={candidate.horizon or 'none'}, "
                      f"qualifiers={len(candidate.qualifiers)})")
        return label

    ledger = (
        "; ".join(item(candidate) for candidate in candidates)
        if candidates
        else "none"
    )
    block = f"\n## Chunk {chunk_id}\nSummary: {summary}\nCandidates: {ledger}\n"
    with memory_path.open("a", encoding="utf-8") as handle:
        handle.write(block)


def _brain_text() -> str:
    if BRAIN_PROMPT.exists():
        return BRAIN_PROMPT.read_text(encoding="utf-8").strip()
    return "No calibration examples are available for this run."


def _conventions_text() -> str:
    if CONVENTIONS_FILE.exists():
        return CONVENTIONS_FILE.read_text(encoding="utf-8").strip()
    return "No house conventions are available for this run."


def load_sources(spec: str) -> list[SourceRecord]:
    """Load an explicit source CSV."""
    return load_source_csv(spec)




def build_parser() -> argparse.ArgumentParser:
    """The run CLI's argument parser. Extracted so the resolved no-flags defaults
    (the model matrix) are testable without invoking the pipeline."""
    parser = argparse.ArgumentParser(description="Markets Recon engine runner")
    parser.add_argument(
        "--sources",
        required=True,
        help="path to a source CSV (canonical columns "
        "firm/date/source/url + optional local_file, with header aliases like "
        "Entity Name/Title/External link accepted). A .pdf URL is downloaded and "
        "read as a PDF; any other URL takes the HTML path.",
    )
    parser.add_argument("--run-id", required=True)
    parser.add_argument(
        "--qualifier-experiment",
        action="store_true",
        help="use the experimental extraction prompt and qualifier output contract",
    )
    parser.add_argument(
        "--qualifier-prompt-version",
        choices=QUALIFIER_ANALYZE_PROMPTS,
        help="select a qualifier extraction prompt (requires --qualifier-experiment, default original)",
    )
    # Defaults below are the model matrix (revamp 2026-10-23); a bare
    # `python -m marketsrecon.run --run-id X --sources ...` resolves to it fully.
    parser.add_argument("--engine", choices=("claude", "codex"), default="codex")
    parser.add_argument(
        "--model",
        default=None,
        help="model for the analyze run: with --engine codex one of "
        f"{', '.join(CODEX_MODELS)} (default {DEFAULT_ANALYZE_CODEX_MODEL}); required with --engine claude",
    )
    parser.add_argument(
        "--effort",
        default="high",
        help="reasoning effort for the analyze run (default high): claude "
        "low|medium|high|xhigh|max; codex low|medium|high|xhigh",
    )
    parser.add_argument(
        "--checker-engine",
        choices=("claude", "codex"),
        default="claude",
        help="engine for the second-reader checker step (default claude)",
    )
    parser.add_argument(
        "--checker-model",
        default="claude-opus-5-5",
        help="model for the checker step (default claude-opus-5-5; required with --checker-engine claude)",
    )
    parser.add_argument(
        "--checker-effort",
        default="high",
        help="reasoning effort for the checker step (default high)",
    )
    parser.add_argument(
        "--checker-context",
        action="store_true",
        help="attach a deterministically routed evidence-context window to each "
        "checked candidate: the quote's surrounding paragraphs on a clean page, "
        "or a visual-fallback flag on a scrambled/OCR/subsequence page (opt-in; "
        "off by default pending A/B validation)",
    )
    parser.add_argument(
        "--arbiter-engine",
        choices=("claude", "codex"),
        default="claude",
        help="engine for the conflict-arbiter step (default claude)",
    )
    parser.add_argument(
        "--arbiter-model",
        default="claude-sonnet-5-5",
        help="model for the arbiter step (default claude-sonnet-5-5; required with --arbiter-engine claude)",
    )
    parser.add_argument(
        "--arbiter-effort",
        default="high",
        help="reasoning effort for the arbiter step (default high)",
    )
    parser.add_argument(
        "--group-notes",
        help="path to a free-text analyst notes file naming which sources to "
        "combine; resolved once into work/<run-id>/groups.json before analysis",
    )
    parser.add_argument(
        "--grouper-engine",
        choices=("claude", "codex"),
        default="codex",
        help="engine for the group-notes resolver step (default codex)",
    )
    parser.add_argument(
        "--grouper-model",
        default="gpt-6-luna",
        help="model for the group-notes resolver (default gpt-6-luna; required with --grouper-engine claude)",
    )
    parser.add_argument(
        "--grouper-effort",
        default="high",
        help="reasoning effort for the group-notes resolver (default high)",
    )
    parser.add_argument(
        "--quote-visual-engine",
        choices=("claude", "codex"),
        default="claude",
        help="engine for tier-3 visual quote verification (default claude)",
    )
    parser.add_argument(
        "--quote-visual-model",
        default="claude-haiku-5-5",
        help="model for tier-3 visual quote verification (default claude-haiku-5-5)",
    )
    parser.add_argument(
        "--quote-visual-effort",
        default="high",
        help="reasoning effort for tier-3 visual quote verification (default high)",
    )
    parser.add_argument(
        "--evidence-engine",
        choices=("claude", "codex"),
        default=sharedevidence.DEFAULT_ENGINE,
        help=f"engine for the shared-evidence gate (default {sharedevidence.DEFAULT_ENGINE})",
    )
    parser.add_argument(
        "--evidence-model",
        default=None,
        help=(
            f"model for the shared-evidence gate (default {sharedevidence.DEFAULT_MODEL} for codex; "
            "required for claude)"
        ),
    )
    parser.add_argument(
        "--evidence-effort",
        default=sharedevidence.DEFAULT_EFFORT,
        help=f"reasoning effort for the shared-evidence gate (default {sharedevidence.DEFAULT_EFFORT})",
    )
    parser.add_argument(
        "--no-evidence-gate",
        action="store_true",
        help="skip the shared-evidence gate (one passage cited for several assets "
        "then keeps every call, as before 2026-10)",
    )
    parser.add_argument(
        "--out-root",
        help="optional root for this run's artifacts: writes to <out-root>/<run-id>/ "
        "and <out-root>/work/<run-id>/ instead of runs/<run-id> and work/<run-id> "
        "(used to keep a production batch out of the test/pilot trees). Default keeps "
        "today's paths.",
    )
    parser.add_argument(
        "--text-layout", choices=TEXT_LAYOUTS,
        help=f"layout for captured text snapshots (default {ingest.DEFAULT_TEXT_LAYOUT})",
    )
    parser.add_argument("--ingest-only", action="store_true")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if args.qualifier_prompt_version is not None and not args.qualifier_experiment:
        parser.error("--qualifier-prompt-version requires --qualifier-experiment")
    analyze_prompt = ANALYZE_PROMPT
    if args.qualifier_experiment:
        analyze_prompt = QUALIFIER_ANALYZE_PROMPTS[args.qualifier_prompt_version or "original"]

    sources = load_sources(args.sources)

    if args.ingest_only:
        work_dir = (
            Path(args.out_root) / "work" / args.run_id
            if args.out_root
            else Path("work") / args.run_id
        )
        snapshot_settings = {} if args.text_layout is None else {"text_layout": args.text_layout}
        for source in sources:
            create_snapshot(source, work_dir, **snapshot_settings)
        return 0

    group_notes_text = None
    grouper_model, grouper_effort = args.grouper_model, args.grouper_effort
    try:
        analyze_model = args.model if args.model is not None else (
            DEFAULT_ANALYZE_CODEX_MODEL if args.engine == "codex" else None
        )
        model, effort = resolve_engine_settings(args.engine, analyze_model, args.effort)
        checker_model, checker_effort = resolve_engine_settings(
            args.checker_engine, args.checker_model, args.checker_effort
        )
        arbiter_model, arbiter_effort = resolve_engine_settings(
            args.arbiter_engine, args.arbiter_model, args.arbiter_effort
        )
        if args.group_notes:
            group_notes_text = Path(args.group_notes).read_text(encoding="utf-8")
            grouper_model, grouper_effort = resolve_engine_settings(
                args.grouper_engine, args.grouper_model, args.grouper_effort
            )
        quote_visual_model, quote_visual_effort = resolve_engine_settings(
            args.quote_visual_engine, args.quote_visual_model, args.quote_visual_effort
        )
        evidence_model_arg = args.evidence_model
        if evidence_model_arg is None and args.evidence_engine == "codex":
            evidence_model_arg = sharedevidence.DEFAULT_MODEL
        evidence_model, evidence_effort = resolve_engine_settings(
            args.evidence_engine, evidence_model_arg, args.evidence_effort
        )
    except (ValueError, OSError) as exc:
        parser.error(str(exc))

    grouper_line = (
        f" | grouper={args.grouper_engine}/{grouper_model}/{grouper_effort}"
        if group_notes_text
        else ""
    )
    print(
        f"run {args.run_id}: engine={args.engine} model={model} effort={effort} | "
        f"checker={args.checker_engine}/{checker_model}/{checker_effort}"
        f"{'+context' if args.checker_context else ''} | "
        f"arbiter={args.arbiter_engine}/{arbiter_model}/{arbiter_effort} | "
        f"quote_visual={args.quote_visual_engine}/{quote_visual_model}/{quote_visual_effort} | "
        f"evidence_gate={'off' if args.no_evidence_gate else f'{args.evidence_engine}/{evidence_model}/{evidence_effort}'}"
        f"{grouper_line}"
    )
    result, chunk_failures, run_dir = run_pipeline(
        sources=sources,
        run_id=args.run_id,
        engine=args.engine,
        model=model,
        effort=effort,
        checker_engine=args.checker_engine,
        checker_model=checker_model,
        checker_effort=checker_effort,
        checker_context=args.checker_context,
        arbiter_engine=args.arbiter_engine,
        arbiter_model=arbiter_model,
        arbiter_effort=arbiter_effort,
        group_notes_text=group_notes_text,
        group_notes_path=args.group_notes,
        grouper_engine=args.grouper_engine,
        grouper_model=grouper_model,
        grouper_effort=grouper_effort,
        quote_visual_engine=args.quote_visual_engine,
        quote_visual_model=quote_visual_model,
        quote_visual_effort=quote_visual_effort,
        evidence_gate=not args.no_evidence_gate,
        evidence_engine=args.evidence_engine,
        evidence_model=evidence_model,
        evidence_effort=evidence_effort,
        text_layout=args.text_layout,
        out_root=args.out_root,
        analyze_prompt=analyze_prompt,
    )
    kept = len(result.output_rows)
    failed = len(result.failures) + len(chunk_failures)
    print(f"run {args.run_id}: {kept} calls kept, {failed} failed -> {run_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
