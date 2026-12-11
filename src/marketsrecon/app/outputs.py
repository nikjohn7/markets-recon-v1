"""View models for the Outputs and summary pages, and download packaging.

Every download path comes from the service's verified outputs, never from
the request: a request names one entry of a fixed allowlist, and the path is
looked up from the batch's completed outputs or the summary's verified
stage outputs, then checked to resolve inside the batch's job directory.
"""
from __future__ import annotations

import io
import json
import zipfile
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from marketsrecon import batch
from marketsrecon.batch_cli import SUMMARY_THROUGH
from marketsrecon.batch_plan import BatchError, access_in_use
from marketsrecon.csvio import read_csv
from marketsrecon.results import load_results
from marketsrecon.summary_plan import (
    expected_firms,
    proposed_call_limit,
    validate_summary_id,
)

from marketsrecon.app import model_choice, service, worker
from marketsrecon.app.errors import AppError, classify, invalid, not_found
from marketsrecon.app.formatting import elapsed, fmt_int, plural
from marketsrecon.app.storage import DataDir

RESULTS_FILE = Path("reconciled") / "results.json"
EXPORTS_DIR = Path("exports")
FAILURES_STEM = "failures-client"

STAGE_LABELS = {"digests": "Source digests", "firm_pages": "Firm pages", "binder": "Word binder"}
THROUGH_LABELS = {"digests": "Source digests", "firm-pages": "Firm pages", "binder": "Word binder"}
STAGE_STATUS = {
    "queued": ("Queued", service.NEUTRAL),
    "running": ("Running", service.RUNNING),
    "interrupted": ("Interrupted", service.NEUTRAL),
    "failed": ("Failed", service.FAILED),
    "completed": ("Done", service.FINISHED),
}
ENGINE_FAMILIES = {"claude": "Claude", "codex": "GPT"}
SUMMARY_ID_RULE = ("Lowercase letters, digits and hyphens, up to 63 characters. Starts with a letter or digit. "
                   "A batch can have several summary IDs.")
FORMAT_MARKDOWN = "Format Markdown (bullets, subheadings, code)"

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

# Download name -> (service output that must be completed, file kind).
BATCH_DOWNLOADS = {
    "results.xlsx": ("export", "results", ".xlsx"),
    "results.csv": ("export", "results", ".csv"),
    "failures.xlsx": ("export", "failures", ".xlsx"),
    "failures.csv": ("export", "failures", ".csv"),
    "export-report.md": ("export", "report", ".md"),
    "results.json": ("reconcile", "json", ".json"),
}
MEDIA_TYPES = {".xlsx": XLSX, ".csv": "text/csv", ".md": "text/markdown", ".json": "application/json"}

# Download name -> (summary stage, served file name).
SUMMARY_DOWNLOADS = {
    "binder.docx": ("binder", "binder.docx"),
    "firm-pages.zip": ("firm_pages", "firm-pages.zip"),
    "digests.zip": ("digests", "source-digests.zip"),
}


# --------------------------------------------------------------------------- #
# Safe paths
# --------------------------------------------------------------------------- #


def _verified_file(path: Path, job_dir: Path) -> Path:
    """`path` resolved, if it is a regular file inside the job directory; else 404."""
    try:
        root = job_dir.resolve(strict=True)
        resolved = Path(path).resolve(strict=True)
    except (OSError, RuntimeError):
        raise not_found("This file is not available.") from None
    if Path(path).is_symlink() or not resolved.is_relative_to(root) or not resolved.is_file():
        raise not_found("This file is not available.")
    return resolved


# --------------------------------------------------------------------------- #
# Results file facts (header line, results version)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ResultsInfo:
    results: int
    documents: int
    review: int
    content_sha256: str | None


@lru_cache(maxsize=32)
def _results_info(path: str, mtime_ns: int, size: int) -> ResultsInfo:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    rows = payload.get("results") or []
    review = sum(1 for row in rows if isinstance(row, dict) and row.get("review_status") in {"review", "strong_review"})
    return ResultsInfo(len(rows), len(payload.get("documents") or []), review, payload.get("content_sha256"))


def results_info(data: DataDir, bid: str, status: batch.BatchStatus | None) -> ResultsInfo | None:
    """Counts and the content hash of the published results; `None` until they are ready."""
    if status is None or not status.state.outputs_ready or "reconcile" not in status.completed_outputs:
        return None
    try:
        path = _verified_file(data.job_dir(bid) / RESULTS_FILE, data.job_dir(bid))
        stat = path.stat()
        return _results_info(str(path), stat.st_mtime_ns, stat.st_size)
    except (AppError, OSError, ValueError):
        return None


def header_line(view: service.BatchView, info: ResultsInfo | None) -> str | None:
    """The line under the batch header; composed from the results for the Finished states."""
    if view.line is not None or info is None:
        return view.line
    read = view.documents - view.failed_documents
    line = (f"{fmt_int(info.results)} results from {fmt_int(read)} of {fmt_int(view.documents)} documents"
            f" · {fmt_int(info.review)} need review")
    if view.failed_documents:
        line += f" · {plural(view.failed_documents, 'document')} failed"
    return line


def batch_busy(data: DataDir, bid: str) -> bool:
    """True while a batch start or resume runs in the background."""
    return worker.live_run(data, bid, operations=worker.BATCH_OPERATIONS) is not None


# --------------------------------------------------------------------------- #
# Exports
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ExportFile:
    file_name: str
    download: str
    contents: str
    rows: str
    optional: bool = False


@dataclass(frozen=True)
class Exports:
    ready: bool
    spreadsheets: bool
    files: tuple[ExportFile, ...] = ()
    created_at: str | None = None
    results_version: str | None = None


def _batch_file(status: batch.BatchStatus, job_dir: Path, name: str) -> Path:
    output, kind, suffix = BATCH_DOWNLOADS[name]
    if kind == "json":
        return job_dir / RESULTS_FILE
    stem = {"results": status.plan.export_stem, "failures": FAILURES_STEM, "report": "export-report"}[kind]
    return job_dir / EXPORTS_DIR / f"{stem}{suffix}"


def _csv_rows(path: Path) -> str:
    try:
        return fmt_int(len(read_csv(path, spreadsheet_escaped=True)[1]))
    except Exception:
        return "—"


def _published_at(status: batch.BatchStatus, stage: str) -> str | None:
    ended = [attempt.ended_at for attempt in status.attempts
             if attempt.stage == stage and attempt.status == "completed" and attempt.ended_at]
    return max(ended, default=None)


def exports(data: DataDir, bid: str, status: batch.BatchStatus | None, info: ResultsInfo | None) -> Exports:
    """The export rows of a batch: only files of completed outputs, once outputs are ready."""
    spreadsheets = status is None or status.plan is None or "export" in status.plan.outputs
    if status is None or status.plan is None or not status.state.outputs_ready:
        return Exports(False, spreadsheets)
    job_dir = data.job_dir(bid)
    files = []
    if "export" in status.completed_outputs:
        results_csv = _batch_file(status, job_dir, "results.csv")
        failures_csv = _batch_file(status, job_dir, "failures.csv")
        results_rows, failures_rows = _csv_rows(results_csv), _csv_rows(failures_csv)
        rows = [
            ("results.xlsx", "Results spreadsheet. Record review decisions here.", results_rows),
            ("results.csv", "Results, same rows as the spreadsheet", results_rows),
            ("failures.xlsx", "Failures spreadsheet: document failures and dropped evidence", failures_rows),
            ("failures.csv", "Failures, same rows as the spreadsheet", failures_rows),
            ("export-report.md", "Export report", "—"),
        ]
        for name, contents, count in rows:
            path = _batch_file(status, job_dir, name)
            if path.is_file():
                files.append(ExportFile(path.name, name, contents, count))
    if "reconcile" in status.completed_outputs and (job_dir / RESULTS_FILE).is_file():
        count = f"{fmt_int(info.results)} results" if info else "—"
        files.append(ExportFile("results.json", "results.json", "Results file (JSON)", count,
                                optional="export" in status.completed_outputs))
    stage = "export" if "export" in status.completed_outputs else "reconcile"
    return Exports(True, spreadsheets, tuple(files), _published_at(status, stage),
                   info.content_sha256 if info else None)


def batch_download(data: DataDir, bid: str, name: str) -> tuple[Path, str, str]:
    """(verified path, download file name, media type) for one allowlisted batch file."""
    if name not in BATCH_DOWNLOADS:
        raise not_found("This file is not available.")
    status = service.batch_status(data, bid)
    output = BATCH_DOWNLOADS[name][0]
    if status is None or status.plan is None or not status.state.outputs_ready \
            or output not in status.completed_outputs or output not in status.plan.outputs:
        raise not_found("This file is not available.")
    path = _verified_file(_batch_file(status, data.job_dir(bid), name), data.job_dir(bid))
    suffix = BATCH_DOWNLOADS[name][2]
    # The served name is the published file's fixed name (for example output-client.xlsx).
    return path, _batch_file(status, Path("."), name).name, MEDIA_TYPES[suffix]


# --------------------------------------------------------------------------- #
# Summary runs
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class StageRow:
    stage: str
    label: str
    completed: int
    expected: int
    status: str
    status_label: str
    colour: str

    @property
    def percent(self) -> float:
        return 100.0 * self.completed / self.expected if self.expected else 0.0

    def as_json(self) -> dict:
        return {"stage": self.stage, "label": self.label, "completed": self.completed, "expected": self.expected,
                "status": self.status, "status_label": self.status_label, "colour": self.colour,
                "percent": round(self.percent, 1), "counts": f"{fmt_int(self.completed)} of {fmt_int(self.expected)}"}


@dataclass(frozen=True)
class SummaryDownload:
    name: str
    label: str
    files: str
    contents: str
    button: str
    aria: str
    mono: bool = False


@dataclass
class SummaryRun:
    sid: str
    view: service.SummaryView | None
    status: batch.SummaryStatus | None
    registered: bool = True
    error: AppError | None = None
    entry: dict = field(default_factory=dict)

    # Plan facts --------------------------------------------------------- #

    @property
    def plan(self):
        return self.status.plan if self.status else None

    @property
    def through(self) -> str:
        return STAGE_LABELS[self.plan.stages[-1]] if self.plan else "—"

    @property
    def binder_title(self) -> str | None:
        return self.plan.settings.binder_title if self.plan else None

    @property
    def has_binder(self) -> bool:
        return bool(self.plan) and "binder" in self.plan.stages

    @property
    def families(self) -> tuple[str, ...]:
        """The model families the plan's steps use."""
        return model_choice.plan_families(self.plan.stage_engines) if self.plan else ()

    @property
    def access(self) -> dict:
        return access_in_use(self.plan.model_access) if self.plan else {}

    @property
    def access_text(self) -> str:
        """"Claude: Subscription", or one sentence per family the plan uses."""
        if not self.plan:
            return "—"
        access = self.access
        parts = [f"{model_choice.FAMILY_NAMES[family]}: {'API' if access.get(family) == 'api' else 'Subscription'}"
                 for family in self.families]
        return ". ".join(parts)

    @property
    def differs(self) -> bool:
        return bool(self.plan) and model_choice.summary_differs(self.plan)

    @property
    def expected_outputs(self) -> str:
        if not self.plan:
            return "—"
        parts = [plural(len(self.plan.sources), "source digest")]
        if "firm_pages" in self.plan.stages:
            parts.append(plural(len(self.plan.firms), "firm page"))
        if "binder" in self.plan.stages:
            parts.append("1 Word binder")
        return ", ".join(parts)

    @property
    def stage_models(self) -> list[tuple[str, str, str, str]]:
        if not self.plan:
            return []
        api = dict(self.plan.model_access.api_models) if self.plan.model_access else {}
        rows = [("Source digests", self.plan.settings.digest, api.get("digest"))]
        if self.plan.settings.firm_page is not None:
            rows.append(("Firm pages", self.plan.settings.firm_page, api.get("firm_page")))
        return [(label, ENGINE_FAMILIES.get(settings.engine, settings.engine), api_model or settings.model,
                 settings.effort) for label, settings, api_model in rows]

    # Progress ----------------------------------------------------------- #

    @property
    def stages(self) -> list[StageRow]:
        if not self.status:
            return []
        rows = []
        for stage in self.status.stages:
            label, colour = STAGE_STATUS.get(stage.status, (stage.status, service.NEUTRAL))
            rows.append(StageRow(stage.stage, STAGE_LABELS.get(stage.stage, stage.stage), stage.completed,
                                 stage.expected, stage.status, label, colour))
        return rows

    @property
    def stages_line(self) -> str:
        return " · ".join(f"{row.label} {fmt_int(row.completed)} of {fmt_int(row.expected)}" for row in self.stages)

    @property
    def calls(self) -> str:
        """"297 of 846" (calls used of the approved limit); `—` before approval."""
        if not self.status or self.status.call_limit is None:
            return "—" if not self.status or not self.status.calls_used else f"{fmt_int(self.status.calls_used)} used"
        return f"{fmt_int(self.status.calls_used)} of {fmt_int(self.status.call_limit)}"

    @property
    def calls_line(self) -> str | None:
        if not self.status or self.status.call_limit is None:
            return None
        return f"{self.calls} calls used"

    @property
    def remain_line(self) -> str | None:
        if not self.status or self.status.call_limit is None:
            return None
        return "Resume uses the existing approval."

    @property
    def done_at(self) -> str | None:
        return self.status.state.updated_at if self.view and self.view.label == "Done" else None

    @property
    def duration(self) -> float | None:
        if not self.done_at or not self.status.attempts:
            return None
        return elapsed(min(attempt.started_at for attempt in self.status.attempts), self.done_at)

    @property
    def keeps_line(self) -> str:
        done = [row.label for row in self.stages if row.completed and row.stage != "binder"]
        kept = " and ".join(label.lower() for label in done) if done else "outputs"
        return f"Verified {kept} are kept; unfinished work restarts in a new attempt."

    # Outputs ------------------------------------------------------------ #

    @property
    def downloadable(self) -> bool:
        return bool(self.status and self.status.state.outputs_ready and self.status.binding_error is None)

    @property
    def downloads(self) -> list[SummaryDownload]:
        if not self.downloadable:
            return []
        outputs = self.status.outputs
        rows = []
        pages = len(outputs.get("firm_pages", ())) or len(self.plan.firms)
        if outputs.get("binder"):
            rows.append(SummaryDownload(
                "binder.docx", "Word binder", "binder.docx",
                f"One Word document with {plural(pages, 'firm page')} and clickable source links.",
                "Download", f"Download binder.docx for {self.sid}", mono=True))
        if outputs.get("firm_pages"):
            count = len(outputs["firm_pages"])
            rows.append(SummaryDownload(
                "firm-pages.zip", "Firm pages", f"{plural(count, 'Markdown file')}",
                "One page per firm, the binder's source text." if self.has_binder else "One page per firm.",
                "Download (ZIP)", f"Download firm pages for {self.sid} (ZIP of {plural(count, 'Markdown file')})"))
        if outputs.get("digests"):
            count = len(outputs["digests"])
            rows.append(SummaryDownload(
                "digests.zip", "Source digests", f"{plural(count, 'JSON file')}",
                "One machine-readable record per source. The firm pages are written from these; they are not "
                "formatted for reading.",
                "Download (ZIP)", f"Download source digests for {self.sid} (ZIP of {plural(count, 'JSON file')})"))
        return rows

    @property
    def outputs_cell(self) -> str:
        if self.view is None:
            return "—"
        if self.view.stale:
            return "None. Batch results changed; plan a new summary."
        if not self.downloadable:
            return "—"
        outputs = self.status.outputs
        parts = []
        if outputs.get("binder"):
            parts.append("binder.docx")
        if outputs.get("firm_pages"):
            parts.append(plural(len(outputs["firm_pages"]), "firm page"))
        if outputs.get("digests"):
            parts.append(plural(len(outputs["digests"]), "source digest"))
        return " · ".join(parts) or "—"

    def progress_json(self) -> dict:
        view = self.view
        return {
            "summary_id": self.sid,
            "label": view.label, "colour": view.colour, "state": view.state, "running": view.running,
            "line": view.line, "calls": self.calls_line,
            "calls_used": self.status.calls_used, "call_limit": self.status.call_limit,
            "stages": [row.as_json() for row in self.stages],
        }


def summary_run(data: DataDir, bid: str, sid: str) -> SummaryRun:
    """One registered summary with its service status and display state (404 if unknown)."""
    record, status, view = service.view_summary(data, bid, sid)
    return SummaryRun(sid, view, status, entry=record.get("summaries", {}).get(sid, {}))


def summary_runs(data: DataDir, bid: str, record: dict) -> list[SummaryRun]:
    """Every summary of the batch: registered ones, then any planned outside the app (read-only)."""
    runs = []
    registered = record.get("summaries", {})
    for sid in sorted(registered, key=lambda key: (registered[key].get("created_at") or "", key), reverse=True):
        try:
            runs.append(summary_run(data, bid, sid))
        except AppError as exc:
            runs.append(SummaryRun(sid, None, None, error=exc, entry=registered[sid]))
    root = data.job_dir(bid) / "summaries"
    if root.is_dir() and not root.is_symlink():
        for path in sorted(root.iterdir()):
            sid = path.name
            if sid in registered or path.is_symlink() or not path.is_dir() or not (path / "plan.json").exists():
                continue
            try:
                validate_summary_id(sid)
                status = batch.summary_status(data.job_dir(bid), sid)
            except BatchError:
                continue
            except Exception as exc:
                runs.append(SummaryRun(sid, None, None, registered=False, error=classify(exc)))
                continue
            runs.append(SummaryRun(sid, service.summary_view(status, record, sid), status, registered=False))
    return runs


def summary_download(data: DataDir, bid: str, sid: str, name: str) -> tuple[str, Path | bytes, str, str]:
    """("file", path, ...) or ("zip", bytes, ...) for one allowlisted summary output, with file name and type."""
    if name not in SUMMARY_DOWNLOADS:
        raise not_found("This file is not available.")
    stage, filename = SUMMARY_DOWNLOADS[name]
    status = service.summary_status(data, bid, sid)
    if not status.state.outputs_ready or status.binding_error is not None or not status.outputs.get(stage):
        raise not_found("This file is not available.")
    job_dir = data.job_dir(bid)
    paths = [_verified_file(path, job_dir) for path in status.outputs[stage]]
    if stage == "binder":
        return "file", paths[0], filename, DOCX
    folder = filename.removesuffix(".zip")
    buffer = io.BytesIO()
    seen: set[str] = set()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in paths:
            if path.name in seen:
                raise AppError("service", "Download refused.", "Two output files share a name.", 500)
            seen.add(path.name)
            archive.write(path, f"{folder}/{path.name}")
    return "zip", buffer.getvalue(), filename, "application/zip"


# --------------------------------------------------------------------------- #
# Summary plan form
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class PlanPreview:
    """What a summary plan of this batch would include, from the published results."""

    included: int
    total: int
    excluded: tuple[str, ...]
    firms: int
    limits: dict


def plan_preview(data: DataDir, bid: str, status: batch.BatchStatus | None) -> PlanPreview | None:
    """Sources and expected outputs for the form; `None` when they cannot be read."""
    if status is None or status.plan is None or not status.state.outputs_ready:
        return None
    try:
        path = _verified_file(data.job_dir(bid) / RESULTS_FILE, data.job_dir(bid))
        results = load_results(path.read_text(encoding="utf-8"))
        with_document = {document.source_id for document in results.documents}
        sources = status.plan.manifest.sources
        included = sum(source.source_id in with_document for source in sources)
        excluded = tuple(f"{source.firm}, {source.source}" for source in sources
                         if source.source_id not in with_document)
        firms = len(expected_firms(results))
    except Exception:
        return None
    limits = {through: proposed_call_limit(included, firms if "firm_pages" in stages else 0)
              for through, stages in SUMMARY_THROUGH.items()}
    return PlanPreview(included, len(sources), excluded, firms, limits)


@dataclass
class PlanForm:
    """The summary plan form. Model fields are those of `model_choice` for the `digest` and
    `firm_page` steps; `action=update` or a shortcut (`all_family`) re-renders the form."""

    summary_id: str = ""
    through: str = "binder"
    title: str = ""
    claude_access: str = "subscription"
    gpt_access: str = "subscription"
    profile: str = model_choice.PRODUCTION
    steps: dict = field(default_factory=dict)
    # Update models or a shortcut: show the chosen models again and build nothing.
    update: bool = False

    @classmethod
    def from_form(cls, form) -> PlanForm:
        def text(key: str, default: str = "") -> str:
            value = form.get(key)
            return value.strip() if isinstance(value, str) else default
        return cls(text("summary_id"), text("through", "binder"), text("title"), text("claude_access", "subscription"),
                   text("gpt_access", "subscription"), text("model_profile", model_choice.PRODUCTION),
                   update=text("action") == "update" or bool(text("all_family")))

    @property
    def modes(self) -> dict:
        return {"claude": self.claude_access, "gpt": self.gpt_access}

    @property
    def models(self) -> model_choice.ModelChoice:
        profile = self.profile if self.profile in model_choice.PROFILES else model_choice.PRODUCTION
        modes = {family: mode if mode in ("subscription", "api") else "subscription"
                 for family, mode in self.modes.items()}
        return model_choice.model_choice(profile, self.steps, model_choice.SUMMARY_STEPS, modes)

    def read_models(self, form) -> None:
        """Read the access, profile and step choices; a 400 `AppError` when one is not allowed."""
        if self.claude_access not in ("subscription", "api") or self.gpt_access not in ("subscription", "api"):
            raise invalid("Model access must be Subscription or API.")
        self.profile = model_choice.read_profile(form, model_choice.PRODUCTION)
        if self.profile == model_choice.CUSTOM:
            self.steps = model_choice.read_steps(form, model_choice.SUMMARY_STEPS, {}, self.modes,
                                                 refresh=self.update)

    def validated(self) -> tuple[str, tuple[str, ...], str | None]:
        """(summary ID, stages, binder title), or a 400 `AppError`."""
        try:
            sid = validate_summary_id(self.summary_id)
        except BatchError:
            raise invalid(f"Enter a valid summary ID. {SUMMARY_ID_RULE}", "Check the summary ID.") from None
        if self.through not in SUMMARY_THROUGH:
            raise invalid("Choose Source digests, Firm pages or Word binder under Run through.")
        if self.claude_access not in ("subscription", "api") or self.gpt_access not in ("subscription", "api"):
            raise invalid("Model access must be Subscription or API.")
        title = self.title if self.through == "binder" and self.title else None
        if title is not None and (len(title) > 200 or any(ord(char) < 32 for char in title)):
            raise invalid("Enter a binder title of up to 200 characters.")
        return sid, tuple(SUMMARY_THROUGH[self.through]), title


__all__ = [
    "BATCH_DOWNLOADS", "SUMMARY_DOWNLOADS", "Exports", "PlanForm", "PlanPreview", "ResultsInfo",
    "SummaryRun", "batch_busy", "batch_download", "exports", "header_line", "plan_preview", "results_info",
    "summary_download", "summary_run", "summary_runs",
]
