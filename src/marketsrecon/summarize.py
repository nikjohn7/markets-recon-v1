"""Generate per-document digests and firm pages, then bind pages into Word.

The reconciled results file supplies every allocation stance. Native documents
and rolling memory supply digest themes. The binder consumes saved pages.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Callable

from marketsrecon.engine_settings import extract_json, resolve_model
from marketsrecon import llm, provenance, results as rc
from marketsrecon.recording import RecordingContext, atomic_json, require_context
from marketsrecon.normalize import normalize_firm
from marketsrecon.ingest import slugify
from marketsrecon.source_records import parse_source_records

from marketsrecon.resources import invocation_root, PROMPTS_DIR
DIGEST_PROMPT = PROMPTS_DIR / "summarize_digest.md"
FIRM_PAGE_PROMPT = PROMPTS_DIR / "summarize_firm_page.md"

# Both reader-summary stages produce client-facing prose, so each is pinned to an
# exact model id rather than the `sonnet` alias: the alias re-points over time and
# the client's approved voice must not silently drift. Stage 1 (digest) reads
# documents at medium effort; stage 2 (firmpages) synthesizes prose at high effort.
# Overridable by flags on every command, like every pipeline step.
PINNED_DIGEST_SONNET_ID = "claude-sonnet-5-5"
PINNED_FIRMPAGE_SONNET_ID = "claude-sonnet-5-5"
DIGEST_ENGINE, DIGEST_MODEL, DIGEST_EFFORT = "claude", PINNED_DIGEST_SONNET_ID, "medium"
FIRMPAGE_ENGINE, FIRMPAGE_MODEL, FIRMPAGE_EFFORT = "claude", PINNED_FIRMPAGE_SONNET_ID, "high"
# Digests and firm pages wait out up to three rate limits per call. Each rate
# limit restarts the call from its initial prompt with a fresh repair budget.
SUMMARY_RATE_LIMIT_RETRIES = 3
SUMMARY_RATE_LIMIT_RESTARTS = True

Runner = Callable[[list[str], str], object]

class SummarizeError(RuntimeError):
    """A fatal problem locating or loading run artifacts."""


# --------------------------------------------------------------------------- #
# Digest plumbing - map a frozen run's artifacts back to per-source inputs
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class RunSource:
    document: rc.DocumentVersion
    native_doc: Path
    memory_path: Path
    chunks_path: Path
    calls: tuple[dict, ...]
    source_records_path: Path | None = None


def _work_dir_for(run_dir: Path) -> Path:
    """The run's work directory holds the per-source ingest artifacts + memory.

    A default run writes outputs to ``runs/<id>`` and work to ``work/<id>``;
    an ``--out-root`` run writes ``<out-root>/<id>`` and ``<out-root>/work/<id>``
    (work is a sibling of the run dir). Prefer the sibling when it exists so
    out-root runs resolve without symlink workarounds; a default-layout run has
    no ``runs/work/<id>`` sibling, so it falls back to the current directory's work path."""
    sibling = run_dir.resolve().parent / "work" / run_dir.name
    if sibling.is_dir():
        return sibling
    return invocation_root() / "work" / run_dir.name


def _call_input(
    result: rc.AuthoritativeResult,
    passages: list[rc.Passage],
    documents: dict[str, rc.DocumentVersion],
    decisions: dict[str, rc.Decision],
) -> dict:
    return {
        "sub_asset_leaf": result.sub_asset_class,
        "view": result.view,
        "basis": result.basis,
        "review_status": result.review_status,
        "review_reasons": [
            {"code": reason.code, "detail": reason.display_text}
            for reason in result.review_reasons
            if reason.passage_id is None or any(p.passage_id == reason.passage_id for p in passages)
        ],
        "resolution": rc.to_plain(result.resolution),
        "decisions": [
            {"decision_id": decision.decision_id, "kind": decision.kind,
             "verdict": decision.verdict, "reason": decision.reason}
            for decision in (decisions[key] for key in result.lineage.decision_ids)
        ],
        "passages": [
            {"source_title": passage.source_title, "date": documents[passage.document_version_id].date_iso,
             "locator": passage.locator.display, "evidence": list(passage.spans),
             "reasoning": passage.reasoning, "checker_note": passage.checker.note}
            for passage in passages
        ],
    }


def load_run_sources(run_dir: Path, data: rc.ResultsFile, *, only: set[str] | None = None) -> list[RunSource]:
    """Attach a run's native context to the results retaining each document's passages."""
    work_dir = _work_dir_for(run_dir)
    if not work_dir.is_dir():
        raise SummarizeError(f"run work directory not found: {work_dir}")
    documents = {d.document_version_id: d for d in data.documents}
    by_source: dict[str, list[rc.DocumentVersion]] = {}
    for document in data.documents:
        by_source.setdefault(document.source_id, []).append(document)
    by_document = rc.results_by_document(data)
    passages = {p.passage_id: p for p in data.passages}
    decisions = {d.decision_id: d for d in data.decisions}

    requested = set(by_source) if only is None else only
    work_sources = {p.name: p for p in work_dir.iterdir() if p.is_dir()}
    missing = requested - (by_source.keys() & work_sources.keys())
    if missing or not requested:
        raise SummarizeError(f"requested source IDs not available in run: {sorted(missing)}")

    # The selected run records which version it ingested. This resolves
    # overlapping hashes, for example unchanged Markdown with an added PDF.
    repeated = {source_id for source_id in requested if len(by_source[source_id]) > 1}
    sidecar = run_dir / "source_records.json"
    manifest = run_dir / "manifest.md"
    recorded_versions: dict[str, list[str]] | None = None
    if (repeated and not sidecar.is_file() and manifest.is_file()
            and "- source records: source_records.json" in manifest.read_text(encoding="utf-8").splitlines()):
        raise SummarizeError("source records are missing for a structured source run")
    if repeated and sidecar.exists():
        records = parse_source_records(sidecar.read_text(encoding="utf-8"))
        recorded_versions = {}
        for record in records.documents:
            if record.source_id in repeated:
                identifier = rc.document_version_id(record.source_id, record.source_sha256, record.pdf_sha256)
                if identifier != record.document_version_id:
                    raise SummarizeError(f"run contains an invalid document version for source: {record.source_id}")
                recorded_versions.setdefault(record.source_id, []).append(identifier)

    sources = []
    for source_id in sorted(requested):
        source_dir = work_sources[source_id]
        memory_path = source_dir / "memory.md"
        chunks_path = source_dir / "chunks.json"
        if not memory_path.is_file() or not chunks_path.is_file():
            raise SummarizeError(f"digest context missing for source: {source_id}")
        versions = by_source[source_id]
        source_records_path = None
        if source_id in repeated and recorded_versions is not None:
            captured = recorded_versions.get(source_id, [])
            versions = [doc for doc in versions if doc.document_version_id in captured]
            if len(captured) != 1 or len(versions) != 1:
                raise SummarizeError(f"recorded document version does not uniquely match results: {source_id}")
            source_records_path = sidecar
        doc, native = _match_native_document(source_dir, versions)
        calls = []
        for result in by_document[doc.document_version_id]:
            local = [passages[key] for key in result.passage_ids
                     if passages[key].document_version_id == doc.document_version_id]
            calls.append(_call_input(result, local, documents, decisions))
        sources.append(RunSource(doc, native, memory_path, chunks_path, tuple(calls), source_records_path))
    return sources


def _match_native_document(
    source_dir: Path, versions: list[rc.DocumentVersion],
) -> tuple[rc.DocumentVersion, Path]:
    """Resolve the exact captured source and optional PDF by their recorded bytes."""
    files = sorted(path for path in source_dir.iterdir() if path.is_file() and not path.is_symlink())

    @cache
    def checksum(path: Path) -> str:
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()

    matches = []
    for document in versions:
        wanted = {document.source_sha256, document.pdf_sha256} - {None}
        matched: dict[str, Path] = {}
        for path in files:
            sha256 = checksum(path)
            if sha256 in wanted:
                matched[sha256] = path
            if wanted == matched.keys():
                # A companion PDF verifies the Markdown version, but full
                # visual reading is reserved for native PDF and printed HTML.
                native = document.source_sha256 if document.source_type == "md" else (
                    document.pdf_sha256 or document.source_sha256
                )
                matches.append((document, matched[native]))
                break
    if not matches:
        raise SummarizeError(f"native document version does not match results: {source_dir.name}")
    if len(matches) > 1:
        raise SummarizeError(f"multiple captured document versions match results: {source_dir.name}")
    return matches[0]


def _versioned_digest_path(out_dir: Path, document: rc.DocumentVersion) -> Path:
    return out_dir / "document-versions" / f"{document.document_version_id}.json"


# --------------------------------------------------------------------------- #
# Stage 1 - per-source digest
# --------------------------------------------------------------------------- #

_STANCE_WORDS = frozenset({"overweight", "neutral", "underweight", "uncertain", "mixed"})


def parse_digest(raw_response: str) -> dict:
    """Validate the stage-1 digest contract; raise so the repair loop re-prompts."""
    payload = json.loads(extract_json(raw_response))
    if not isinstance(payload, dict):
        raise ValueError("digest response must be a JSON object")
    for field in ("firm", "document_title"):
        value = payload.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"digest needs a non-empty {field}")
    for field in ("url", "date"):
        if not isinstance(payload.get(field, ""), str):
            raise ValueError(f"digest {field} must be a string")
    themes = payload.get("themes")
    if not isinstance(themes, list):
        raise ValueError("digest themes must be a list")
    for theme in themes:
        if not isinstance(theme, dict):
            raise ValueError("each theme must be an object")
        if not isinstance(theme.get("label"), str) or not theme["label"].strip():
            raise ValueError("each theme needs a non-empty label")
        if not isinstance(theme.get("summary"), str):
            raise ValueError("each theme needs a summary string")
        points = theme.get("points", [])
        if not isinstance(points, list) or not all(isinstance(p, str) for p in points):
            raise ValueError("theme points must be a list of strings")
    stances = payload.get("stances")
    if not isinstance(stances, list):
        raise ValueError("digest stances must be a list")
    for stance in stances:
        if not isinstance(stance, dict):
            raise ValueError("each stance must be an object")
        if not isinstance(stance.get("asset_class"), str) or not stance["asset_class"].strip():
            raise ValueError("each stance needs a non-empty asset_class")
        if stance.get("stance") not in _STANCE_WORDS:
            raise ValueError(f"stance must be one of {sorted(_STANCE_WORDS)}; got {stance.get('stance')!r}")
        if not isinstance(stance.get("detail", ""), str):
            raise ValueError("stance detail must be a string")
    return payload


def digest_source(
    source: RunSource,
    *,
    engine: str,
    model: str | None,
    effort: str | None,
    runner: Runner | None = None,
    context: RecordingContext | None = None,
) -> dict:
    """Generate document themes alongside stances projected from results."""
    doc = source.document
    identity = {"firm": doc.firm, "document_title": doc.title, "url": doc.url, "date": doc.date_iso or ""}
    inputs = {
        "source_id": doc.source_id,
        **identity,
        "native_source_path": str(source.native_doc.resolve()),
        "kept_calls": list(source.calls),
    }
    context = require_context(context)
    input_files = (*context.input_files, source.native_doc, source.memory_path, source.chunks_path)
    if source.source_records_path is not None:
        input_files += (source.source_records_path,)
    context = context.for_stage(
        "digest", source_id=doc.source_id, chunk_id=None,
        input_files=input_files,
        upstream_lineage=(doc.document_version_id,),
        document_read=source.native_doc,
        document_sha256=doc.source_sha256 if doc.source_type == "md" else (doc.pdf_sha256 or doc.source_sha256),
        native_markdown=doc.source_type == "md",
    )
    result = llm.call_parsed(
        DIGEST_PROMPT,
        inputs,
        engine=engine,
        model=model,
        effort=effort,
        runner=runner,
        template_vars={"memory": source.memory_path.read_text(encoding="utf-8")},
        parser=parse_digest, context=context, rate_limit_retries=SUMMARY_RATE_LIMIT_RETRIES,
        rate_limit_restarts=SUMMARY_RATE_LIMIT_RESTARTS,
    )
    stances = [
        {"asset_class": call["sub_asset_leaf"], "stance": rc.VIEW_WORDS[call["view"]].lower(),
         "detail": "Unresolved" if call["resolution"]["status"] == "unresolved" else "",
         "review_status": call["review_status"], "resolution": call["resolution"]}
        for call in source.calls
    ]
    return {**identity, "themes": result.payload["themes"], "stances": stances}


def run_digests(
    run_dir: Path,
    results_path: Path,
    out_dir: Path,
    *,
    only: set[str] | None = None,
    engine: str = DIGEST_ENGINE,
    model: str | None = DIGEST_MODEL,
    effort: str | None = DIGEST_EFFORT,
    runner: Runner | None = None,
    context: RecordingContext | None = None,
) -> list[Path]:
    """Write one digest per selected source using the reconciled results."""
    run_dir = run_dir.resolve()
    data = rc.load_results(results_path.read_text(encoding="utf-8"))
    version = data.content_sha256
    sources = load_run_sources(run_dir, data, only=only)
    context = context or RecordingContext(run_dir.name or "digest", _work_dir_for(run_dir) / "model-records", "digest")
    context = context.for_stage("digest", input_files=(results_path,))
    input_paths = [results_path]
    for source in sources:
        input_paths.extend([source.memory_path, source.chunks_path, source.native_doc])
        if source.source_records_path is not None and source.source_records_path not in input_paths:
            input_paths.append(source.source_records_path)
    captured = provenance.capture_stage(input_paths)
    source_counts = Counter(d.source_id for d in data.documents)
    written: list[Path] = []
    for source in sources:
        payload = digest_source(source, engine=engine, model=model, effort=effort, runner=runner, context=context)
        doc = source.document
        if source_counts[doc.source_id] > 1:
            path = _versioned_digest_path(out_dir, doc)
            payload["document_version_id"] = doc.document_version_id
        else:
            path = out_dir / f"{doc.source_id}.json"
        atomic_json(path, {**payload, "results_content_sha256": version})
        written.append(path)
    _write_provenance(out_dir, "digest", input_paths, context, captured)
    return written


def parse_firm_page(raw_response: str) -> str:
    """Return the firm page as markdown; raise if it is missing its shape so the
    repair loop re-prompts. The page must open with an `# ` heading and carry a
    `## Sources` section (both required by the prompt)."""
    text = raw_response.strip()
    if text.startswith("```"):
        text = extract_json(text)  # strips a stray code fence symmetrically
    if not text:
        raise ValueError("firm page is empty")
    if not text.startswith("# "):
        raise ValueError("firm page must begin with an `# Firm` heading")
    if not re.search(r"(?im)^##\s+sources\b", text):
        raise ValueError("firm page must contain a `## Sources` section")
    return text


def write_firm_page(
    firm: str,
    digests: list[dict],
    final_calls: list[dict],
    sources: list[dict[str, str]],
    *,
    engine: str,
    model: str | None,
    effort: str | None,
    runner: Runner | None = None,
    context: RecordingContext | None = None,
) -> str:
    context = require_context(context).for_stage("firm_page", source_id=None, chunk_id=None)
    inputs = {
        "firm": firm,
        "digests": digests,
        "final_calls": final_calls,
        "sources": sources,
    }
    result = llm.call_parsed(
        FIRM_PAGE_PROMPT,
        inputs,
        engine=engine,
        model=model,
        effort=effort,
        runner=runner,
        parser=parse_firm_page, repair_format="Markdown", context=context,
        rate_limit_retries=SUMMARY_RATE_LIMIT_RETRIES,
        rate_limit_restarts=SUMMARY_RATE_LIMIT_RESTARTS,
    )
    return result.payload


def run_firmpages(
    digests_dir: Path,
    results_path: Path,
    out_dir: Path,
    *,
    firms: set[str] | None = None,
    engine: str = FIRMPAGE_ENGINE,
    model: str | None = FIRMPAGE_MODEL,
    effort: str | None = FIRMPAGE_EFFORT,
    runner: Runner | None = None,
    context: RecordingContext | None = None,
) -> list[Path]:
    """Write each firm's page and record the results-file content version."""
    if not digests_dir.is_dir():
        raise SummarizeError(f"digests directory not found: {digests_dir}")
    data = rc.load_results(results_path.read_text(encoding="utf-8"))
    version = data.content_sha256
    documents = {d.document_version_id: d for d in data.documents}
    source_counts = Counter(d.source_id for d in data.documents)
    paths = {p.stem: p for p in digests_dir.glob("*.json")}
    passages = {p.passage_id: p for p in data.passages}
    decisions = {d.decision_id: d for d in data.decisions}
    finals_by_firm: dict[str, list[rc.AuthoritativeResult]] = {}
    docs_by_firm: dict[str, dict[str, rc.DocumentVersion]] = {}
    for doc in data.documents:
        docs_by_firm.setdefault(doc.firm_key, {})[doc.document_version_id] = doc
    for result in rc.results_by_firm(data):
        finals_by_firm.setdefault(result.firm_key, []).append(result)
        firm_docs = docs_by_firm.setdefault(result.firm_key, {})
        for key in result.passage_ids:
            doc = documents[passages[key].document_version_id]
            firm_docs[doc.document_version_id] = doc

    wanted = {normalize_firm(firm) for firm in firms} if firms is not None else set(docs_by_firm)
    if not wanted or wanted - docs_by_firm.keys():
        raise SummarizeError(f"requested firms not found in batch: {sorted(wanted - docs_by_firm.keys())}")
    batches = []
    for firm_key in sorted(wanted):
        docs = sorted(docs_by_firm[firm_key].values(),
                      key=lambda doc: (doc.title, doc.source_id, doc.document_version_id))
        results = finals_by_firm.get(firm_key, [])
        firm = results[0].firm if results else docs[0].firm
        calls = [
            _call_input(result, [passages[key] for key in result.passage_ids], documents, decisions)
            for result in results
        ]
        digests = []
        inputs = [results_path]
        for doc in docs:
            versioned = source_counts[doc.source_id] > 1
            digest_path = _versioned_digest_path(digests_dir, doc) if versioned else paths.get(doc.source_id)
            if digest_path is None or not digest_path.is_file():
                reference = doc.document_version_id if versioned else doc.source_id
                raise SummarizeError(f"digest missing for source: {reference}")
            digest = parse_digest(digest_path.read_text(encoding="utf-8"))
            if digest.get("results_content_sha256") != version:
                raise SummarizeError(f"digest was generated from different results: {digest_path}")
            if versioned and digest.get("document_version_id") != doc.document_version_id:
                raise SummarizeError(f"digest was generated from a different document version: {digest_path}")
            inputs.append(digest_path)
            digests.append({"document_title": doc.title, "date": doc.date_iso or "", "themes": digest["themes"]})
        sources = [{"title": title, "url": url} for title, url in dict.fromkeys((d.title, d.url) for d in docs)]
        batches.append((firm, calls, sources, digests, inputs))

    record_out_dir = out_dir.resolve()
    context = context or RecordingContext(
        record_out_dir.name or "firm-page",
        record_out_dir.parent / "work" / record_out_dir.name / "model-records", "firm_page",
    )
    input_paths = list(dict.fromkeys(path for *_, inputs in batches for path in inputs))
    captured = provenance.capture_stage(input_paths)
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for firm, calls, sources, digests, inputs in batches:
        page = write_firm_page(
            firm, digests, calls, sources, engine=engine, model=model, effort=effort, runner=runner,
            context=context.for_stage("firm_page", input_files=tuple(inputs)),
        )
        path = out_dir / f"{slugify(firm)}.md"
        unresolved = [
            f"- {call['sub_asset_leaf']}: {rc.VIEW_WORDS[call['view']]}"
            for call in calls if call["resolution"]["status"] == "unresolved"
        ]
        if unresolved:
            source_section = re.search(r"(?im)^##\s+sources\b", page)
            page = (page[:source_section.start()].rstrip() + "\n\n## Unresolved allocation calls\n"
                    + "\n".join(unresolved) + "\n\n" + page[source_section.start():])
        page_bytes = (page.replace("—", "-").rstrip() + "\n").encode("utf-8")
        path.write_bytes(page_bytes)
        atomic_json(path.with_suffix(".results.json"), {
            "results_content_sha256": version, "page_sha256": hashlib.sha256(page_bytes).hexdigest(),
        })
        written.append(path)
    _write_provenance(out_dir, "firm_page", input_paths, context, captured)
    return written


# --------------------------------------------------------------------------- #
# Offline Word binder
# --------------------------------------------------------------------------- #

_MD_LINK = re.compile(r"\[([^\]]+)\]\(([^)]*)\)")
_BOLD = re.compile(r"\*\*([^*]+)\*\*")
_SUBHEADING = re.compile(r"(#{3,6})[ \t]+(.+)")
_SUB_BULLET = re.compile(r"[-*+][ \t]+(.+)")
_CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)")


def _strip_inline(text: str) -> str:
    return _BOLD.sub(r"\1", text).strip()


def _add_hyperlink(paragraph, url: str, text: str) -> None:
    """Add a hyperlink run to a python-docx paragraph. Falls back to visible
    ``text (url)`` plain text when no URL is present."""
    from docx.oxml.ns import qn
    from docx.oxml import OxmlElement

    if not url:
        paragraph.add_run(text)
        return
    part = paragraph.part
    r_id = part.relate_to(
        url,
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink",
        is_external=True,
    )
    link = OxmlElement("w:hyperlink")
    link.set(qn("r:id"), r_id)
    run = OxmlElement("w:r")
    run_props = OxmlElement("w:rPr")
    style = OxmlElement("w:rStyle")
    style.set(qn("w:val"), "Hyperlink")
    run_props.append(style)
    run.append(run_props)
    text_el = OxmlElement("w:t")
    text_el.text = text
    run.append(text_el)
    link.append(run)
    paragraph._p.append(link)


def _render_page(document, markdown: str) -> None:
    """Render one firm markdown page into the docx (headings, bullets, sources)."""
    in_sources = False
    for raw_line in markdown.splitlines():
        line = raw_line.rstrip()
        if not line.strip():
            continue
        if line.startswith("# "):
            document.add_heading(_strip_inline(line[2:]), level=1)
            in_sources = False
        elif line.startswith("## "):
            heading = _strip_inline(line[3:])
            document.add_heading(heading, level=2)
            in_sources = heading.lower().startswith("sources")
        elif line.startswith(("- ", "* ")):
            _render_bullet(document, line[2:].strip(), in_sources)
        elif re.match(r"^\d+\.\s+", line):
            document.add_paragraph(_strip_inline(re.sub(r"^\d+\.\s+", "", line)), style="List Number")
        else:
            document.add_paragraph(_strip_inline(line))


def _render_bullet(document, body: str, in_sources: bool) -> None:
    paragraph = document.add_paragraph(style="List Bullet")
    link = _MD_LINK.search(body)
    if in_sources and link:
        _add_hyperlink(paragraph, link.group(2).strip(), link.group(1).strip())
    else:
        paragraph.add_run(_strip_inline(body))


def _format_markdown_paragraphs(document) -> None:
    """Format extra Markdown constructs that were rendered as plain text."""
    for paragraph in document.paragraphs:
        runs = paragraph.runs
        if paragraph.style.name == "Normal" and len(runs) == 1:
            if heading := _SUBHEADING.fullmatch(runs[0].text):
                paragraph.style = f"Heading {len(heading[1])}"
                runs[0].text = heading[2]
        for run in runs:
            text = _CODE_SPAN.sub(r"\2", run.text)
            if text != run.text:
                run.text = text
        if paragraph.style.name == "Normal" and len(runs) == 1:
            if bullet := _SUB_BULLET.fullmatch(runs[0].text):
                paragraph.style = "List Bullet 2"
                runs[0].text = bullet[1]


def bind_pages(
    pages_dir: Path, out_path: Path, *, title: str | None = None, format_markdown: bool = False,
) -> Path:
    """Merge every ``*.md`` firm page (filename-sorted) into one Word document,
    a page break between firms. Content is deterministic given the same pages."""
    from docx import Document

    pages = sorted(pages_dir.glob("*.md"))
    if not pages:
        raise SummarizeError(f"no firm pages (*.md) found in {pages_dir}")

    captured = provenance.capture_stage(pages)
    document = Document()
    if title:
        document.add_heading(title, level=0)
        document.add_page_break()
    for index, page in enumerate(pages):
        if index:
            document.add_page_break()
        _render_page(document, page.read_text(encoding="utf-8"))
    if format_markdown:
        _format_markdown_paragraphs(document)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    document.save(str(out_path))
    _write_provenance(out_path.parent, "bind", pages, None, captured)
    return out_path


def _unconverted_markdown(text: str) -> bool:
    """Whether a plain paragraph still holds a heading or bullet the formatter converts."""
    return bool(_SUBHEADING.fullmatch(text) or _SUB_BULLET.fullmatch(text))


def _formatted_plain_texts(markdown: str) -> list[str]:
    """The plain paragraphs that Markdown formatting deliberately keeps for a page.

    A heading or bullet written inside a code span keeps its marks once the
    span is removed, because the formatter matches headings before it removes
    code spans and only reformats a bullet that was outside one.
    """
    kept = []
    for raw_line in markdown.splitlines():
        line = raw_line.rstrip()
        if (not line.strip() or line.startswith(("# ", "## ", "- ", "* "))
                or re.match(r"^\d+\.\s+", line)):
            continue
        text = _strip_inline(line)
        if _SUBHEADING.fullmatch(text):
            continue
        text = _CODE_SPAN.sub(r"\2", text)
        if not _SUB_BULLET.fullmatch(text):
            kept.append(text)
    return kept


def _page_heading(markdown: str, *, format_markdown: bool) -> str | None:
    """The firm heading the binder renders from a page's opening ``# `` line."""
    first = markdown.splitlines()[0].rstrip() if markdown else ""
    if not first.startswith("# "):
        return None
    heading = _strip_inline(first[2:])
    return _CODE_SPAN.sub(r"\2", heading) if format_markdown else heading


def _page_source_links(markdown: str) -> list[tuple[str, str]]:
    """The (text, URL) hyperlinks the binder renders from a page's Sources bullets."""
    links, in_sources = [], False
    for raw_line in markdown.splitlines():
        line = raw_line.rstrip()
        if line.startswith("# "):
            in_sources = False
        elif line.startswith("## "):
            in_sources = _strip_inline(line[3:]).lower().startswith("sources")
        elif in_sources and line.startswith(("- ", "* ")):
            link = _MD_LINK.search(line[2:].strip())
            if link:
                links.append((link.group(1).strip(), link.group(2).strip()))
    return links


def verify_binder_document(
    binder: Path, pages_dir: Path, *, title: str | None, format_markdown: bool,
    expected_pages: int | None = None,
) -> None:
    """Check a bound Word binder's structure against the firm pages it binds.

    The binder must hold the requested title (and no title when none was
    requested), one firm heading per page in page order, exactly one page break
    after the title and between consecutive firms, the Sources hyperlinks of
    every page in order with http(s) targets, and, when Markdown formatting is
    on, no plain paragraph holding a heading (three to six marks) or bullet that
    the formatter should have converted. Other characters such as backticks,
    underscores or asterisks are page text the formatter keeps. ``expected_pages`` is the number of firm
    pages the caller expects. Raises ``SummarizeError`` naming each failed check.
    """
    from urllib.parse import urlsplit

    from docx import Document
    from docx.oxml.ns import qn

    pages = [page.read_text(encoding="utf-8") for page in sorted(Path(pages_dir).glob("*.md"))]
    document = Document(str(binder))
    body = document.element.body
    paragraphs = document.paragraphs
    problems = []

    if expected_pages is not None and len(pages) != expected_pages:
        problems.append(f"{len(pages)} firm pages bound, {expected_pages} expected")
    titles = [paragraph.text for paragraph in paragraphs if paragraph.style.name == "Title"]
    if titles != ([title] if title else []):
        problems.append(f"title {titles!r} differs from the requested title {title!r}")

    expected_headings = [_page_heading(page, format_markdown=format_markdown) for page in pages]
    if None in expected_headings:
        problems.append("a firm page does not open with an `# ` firm heading")
    headings = [paragraph.text for paragraph in paragraphs if paragraph.style.name == "Heading 1"]
    if headings != expected_headings:
        problems.append(f"firm headings {headings!r} differ from the pages' headings in page order")

    # Walk the body: a title's break precedes the first firm heading, and each
    # later firm heading follows exactly one break; no break follows the last.
    page_break = qn("w:type")
    breaks_before, since_heading, seen_heading = [], 0, False
    for paragraph in paragraphs:
        if paragraph.style.name == "Heading 1":
            breaks_before.append(since_heading)
            since_heading, seen_heading = 0, True
        since_heading += sum(br.get(page_break) == "page" for br in paragraph._p.iter(qn("w:br")))
    all_breaks = sum(br.get(page_break) == "page" for br in body.iter(qn("w:br")))
    expected_breaks = [1 if title else 0] + [1] * (len(headings) - 1) if headings else []
    if (breaks_before != expected_breaks or (seen_heading and since_heading)
            or all_breaks != (1 if title else 0) + max(len(headings) - 1, 0)):
        problems.append("page breaks do not separate the title and each firm exactly once")

    hyperlinks, bad_targets = [], []
    for link in body.iter(qn("w:hyperlink")):
        relation = document.part.rels.get(link.get(qn("r:id")))
        text = "".join(node.text or "" for node in link.iter(qn("w:t")))
        target = relation.target_ref if relation is not None else ""
        hyperlinks.append((text, target))
        parts = urlsplit(target)
        if relation is None or not relation.is_external or parts.scheme not in {"http", "https"} or not parts.netloc:
            bad_targets.append(target)
    if bad_targets:
        problems.append(f"source hyperlinks are not http(s) links: {bad_targets[:5]!r}")
    page_links = [link for page in pages for link in _page_source_links(page)]
    if empty := [text for text, target in page_links if not target]:
        # The prompt lists a source with no URL as plain text, not as ``[Title]()``.
        problems.append(f"Sources links with no destination: {empty[:5]!r}")
    elif hyperlinks != page_links:
        problems.append("source hyperlinks differ from the pages' Sources links")

    if format_markdown:
        # A paragraph may keep Markdown marks only where its own firm page wrote
        # them inside a code span; the firm headings split the body into pages.
        kept_by_page = [set(_formatted_plain_texts(page)) for page in pages]
        leftovers, page_index = [], -1
        for paragraph in paragraphs:
            if paragraph.style.name == "Heading 1":
                page_index += 1
                continue
            kept = kept_by_page[page_index] if 0 <= page_index < len(kept_by_page) else set()
            if (paragraph.style.name == "Normal" and _unconverted_markdown(paragraph.text)
                    and paragraph.text not in kept):
                leftovers.append(paragraph.text[:120])
        if leftovers:
            problems.append(f"Markdown markers remain in {len(leftovers)} paragraphs, first {leftovers[0]!r}")

    if problems:
        raise SummarizeError("binder failed verification: " + "; ".join(problems))


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def _resolve_model(engine: str, model: str | None, default_model: str | None) -> str | None:
    """Resolve the digest or firm-page default supplied by the caller."""
    return resolve_model(engine, model, default_model)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m marketsrecon.summarize",
        description="Reader summaries: per-source digests -> per-firm pages -> Word binder.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_digest = sub.add_parser("digest", help="Stage 1: per-source digests from a frozen run")
    p_digest.add_argument("--run", required=True, type=Path, help="frozen run dir (runs/<name>; read-only)")
    p_digest.add_argument("--results", required=True, type=Path)
    p_digest.add_argument("--out-dir", required=True, type=Path)
    p_digest.add_argument("--sources", nargs="+", default=None, help="source IDs in this run when digesting part of a batch (default: all batch documents)")
    p_digest.add_argument("--engine", default=DIGEST_ENGINE)
    p_digest.add_argument("--model", default=None)
    p_digest.add_argument("--effort", default=DIGEST_EFFORT)

    p_firm = sub.add_parser("firmpages", help="Stage 2: per-firm markdown pages")
    p_firm.add_argument("--digests", required=True, type=Path)
    p_firm.add_argument("--results", required=True, type=Path)
    p_firm.add_argument("--out-dir", required=True, type=Path)
    p_firm.add_argument("--firms", nargs="+", default=None)
    p_firm.add_argument("--engine", default=FIRMPAGE_ENGINE)
    p_firm.add_argument("--model", default=None)
    p_firm.add_argument("--effort", default=FIRMPAGE_EFFORT)

    p_bind = sub.add_parser("bind", help="deterministic python-docx binder")
    p_bind.add_argument("--pages", required=True, type=Path)
    p_bind.add_argument("--out", required=True, type=Path)
    p_bind.add_argument("--title", default=None)
    p_bind.add_argument(
        "--format-markdown", action="store_true",
        help="format additional Markdown heading levels, nested bullets and inline code",
    )

    args = parser.parse_args(argv)

    if args.command == "digest":
        model = _resolve_model(args.engine, args.model, DIGEST_MODEL)
        written = run_digests(
            args.run,
            args.results,
            args.out_dir,
            only=set(args.sources) if args.sources else None,
            engine=args.engine,
            model=model,
            effort=args.effort,
        )
        print(f"digest: wrote {len(written)} source digests -> {args.out_dir}")
    elif args.command == "firmpages":
        model = _resolve_model(args.engine, args.model, FIRMPAGE_MODEL)
        written = run_firmpages(
            args.digests,
            args.results,
            args.out_dir,
            firms=set(args.firms) if args.firms else None,
            engine=args.engine,
            model=model,
            effort=args.effort,
        )
        print(f"firmpages: wrote {len(written)} firm pages -> {args.out_dir}")
    elif args.command == "bind":
        out = bind_pages(args.pages, args.out, title=args.title, format_markdown=args.format_markdown)
        print(f"bind: wrote {out}")
    return 0


def _write_provenance(out_dir: Path, stage: str, inputs: list[Path], context, captured) -> None:
    report = out_dir / "provenance" / f"{stage}.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("\n".join(provenance.stage_lines(stage, inputs, context=context, captured=captured)), encoding="utf-8")


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
