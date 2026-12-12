"""Home, new batch, draft setup, group notes, Review and start, and delete.

Form fields (stable; tests drive them):

    POST /batches                             name (optional), files (repeatable: the CSV and its files,
                                              a dropped folder's files, or one .zip)
    POST /batches/{bid}/files                 files (repeatable, as above)
    POST /batches/{bid}/plan                  name, outputs, claude_access, gpt_access, return_to, and the
                                              model fields below (all optional; missing ones keep the saved
                                              draft choices)
    POST /batches/{bid}/models                the same fields; saves them and returns to setup. The
                                              Recommended settings, All Claude and All GPT buttons submit
                                              here with `preset` when the page has no JavaScript.
    POST /batches/{bid}/delete                delete the batch and its summaries
    POST /batches/{bid}/group-notes           notes (file) or notes_text (text); neither re-previews
                                              the stored notes
    POST /batches/{bid}/group-notes/approve   request_sha256

`outputs` is "results_and_spreadsheets" or "results_only"; `claude_access`
and `gpt_access` are "subscription" or "api". The model fields are `preset`
("recommended", "claude" or "gpt") and per step stage `S` (`analyze`,
`checker`, `arbiter`, `quote_visual`, `evidence`, `reconcile`, `grouper`):
`family_S`, `model_S`, `model_other_S`, `effort_S` and `shown_family_S` (see
`model_choice`). Every POST also carries `csrf_token`.
"""
from __future__ import annotations

import os
import shutil
import threading
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from marketsrecon import results as results_module
from marketsrecon.api_transport import OPENAI_API_URL, OPENAI_BASE_URL_ENV
from marketsrecon.batch_dispatch import read_calls
from marketsrecon.batch_groups import GroupingRequest, read_grouping_request, verify_grouping
from marketsrecon.batch_plan import GroupBinding, build_units
from marketsrecon.batch_store import JobStore
from marketsrecon.model_access import ANTHROPIC_KEY_ENV, OPENAI_KEY_ENV, REQUEST_MODES, ModelAccessError, normalize_base_url

from marketsrecon.app import model_choice, service, validation, worker
from marketsrecon.app.errors import BUSY_DETAIL, BUSY_TITLE, AppError, classify, invalid
from marketsrecon.app.storage import (
    ACCESS_CHOICES, OUTPUT_CHOICES, DataDir, check_name, default_name, valid_batch_id,
)
from marketsrecon.app.web import data, redirect, render

router = APIRouter()

MAX_NOTES_BYTES = 1024 * 1024
GROUP_OPERATIONS = ("group_resolve",)
BUSY_KINDS = frozenset({"busy", "batch_busy", "summary_running"})
RESOLVE_REASON = "Group the documents from your notes, or remove the notes, to continue."
RECENT_SUMMARIES = 5
HOW_IT_WORKS = (
    ("Upload", "Choose your CSV and all the files it lists, or one zip of them."),
    ("Check", "Fix anything the check flags, and keep or change the models."),
    ("Start", "Review the documents and press Start. Large batches can run in rounds."),
    ("Results", "Read each view with its evidence, download the spreadsheets and write summaries."),
)


# --------------------------------------------------------------------------- #
# Home
# --------------------------------------------------------------------------- #


@dataclass
class HomeRow:
    bid: str
    name: str
    created_at: str | None
    href: str
    kind: str = "ok"  # ok | old_plan | error
    label: str | None = None
    colour: str = "neutral"
    line: str | None = None
    documents: int | None = None
    progress: tuple[int, int] | None = None
    results: int | None = None
    needs_review: int | None = None
    failures: int | None = None
    summaries: str | None = None
    error: AppError | None = None
    busy: bool = False


@dataclass(frozen=True)
class SummaryRow:
    bid: str
    sid: str
    batch_name: str
    created_at: str | None
    label: str
    colour: str
    href: str


@dataclass(frozen=True)
class SetupItem:
    label: str
    ready: bool
    text: str


_LAST_KNOWN: dict[str, HomeRow] = {}
_RESULTS_CACHE: dict[str, tuple[tuple[int, int], tuple[int, int]]] = {}
_CACHE_LOCK = threading.Lock()


def _result_counts(data_dir: DataDir, bid: str) -> tuple[int | None, int | None]:
    """(results, results needing review) from the batch's validated results file."""
    path = data_dir.job_dir(bid) / "reconciled" / "results.json"
    try:
        info = path.stat()
        key = (info.st_size, info.st_mtime_ns)
        with _CACHE_LOCK:
            cached = _RESULTS_CACHE.get(bid)
        if cached and cached[0] == key:
            return cached[1]
        loaded = results_module.load_results(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, None
    counts = (len(loaded.results), sum(result.review_status != "none" for result in loaded.results))
    with _CACHE_LOCK:
        _RESULTS_CACHE[bid] = (key, counts)
    return counts


def _home_row(data_dir: DataDir, bid: str, record: dict) -> HomeRow:
    href = f"/batches/{bid}" if record.get("frozen_at") else f"/batches/{bid}/setup"
    row = HomeRow(bid, record.get("name", ""), record.get("created_at"), href)
    try:
        _, _, view = service.view_batch(data_dir, bid, listing=True)
    except Exception as exc:
        error = classify(exc)
        if error.kind in BUSY_KINDS:
            last = _LAST_KNOWN.get(bid)
            if last is not None:
                return HomeRow(**{**last.__dict__, "name": row.name, "href": href, "busy": True})
            row.busy = True
            return row
        row.kind = "old_plan" if error.kind == "old_plan" else "error"
        row.error = error
        return row

    row.label, row.colour = view.label, view.colour
    if view.state == "draft" or view.label in ("Failed", "Interrupted", "Paused"):
        row.line = view.line
    if view.documents:
        row.documents = view.documents
    if view.state not in ("draft", "queued") and view.documents:
        row.progress = (view.documents_done, view.documents)
        row.failures = view.failed_documents
    if view.outputs_ready:
        if "reconcile" in view.outputs:
            row.results, row.needs_review = _result_counts(data_dir, bid)
        count = len(record.get("summaries") or {})
        row.summaries = "None" if count == 0 else str(count)
    _LAST_KNOWN[bid] = row
    return row


def _recent_summaries(data_dir: DataDir, batches: list[tuple[str, dict]]) -> list[SummaryRow]:
    entries = [(entry.get("created_at") or "", bid, sid, record) for bid, record in batches
               for sid, entry in (record.get("summaries") or {}).items()]
    rows = []
    for created, bid, sid, record in sorted(entries, key=lambda item: item[:3], reverse=True)[:RECENT_SUMMARIES]:
        try:
            _, _, view = service.view_summary(data_dir, bid, sid, listing=True)
            label, colour = view.label, view.colour
        except AppError:
            label, colour = "Not available now", "neutral"
        rows.append(SummaryRow(bid, sid, record.get("name", ""), created or None, label, colour,
                               f"/batches/{bid}/summaries/{sid}"))
    return rows


def setup_check() -> list[SetupItem]:
    """Which model access this computer is ready for: the subscription apps and the API keys."""
    items = []
    for family, binary, key in (("Claude", "claude", ANTHROPIC_KEY_ENV), ("GPT", "codex", OPENAI_KEY_ENV)):
        found = shutil.which(binary) is not None
        items.append(SetupItem(f"{family} subscription", found, "found" if found else "not found"))
        present = bool((os.environ.get(key) or "").strip())
        items.append(SetupItem(f"{family} API key", present, "set" if present else "missing"))
    return items


@router.get("/")
def home(request: Request):
    data_dir = data(request)
    batches = data_dir.batches()
    rows = [_home_row(data_dir, bid, record) for bid, record in batches]
    busy_rows = [row for row in rows if row.busy]
    return render(request, "home.html", {
        "rows": rows, "busy_rows": busy_rows, "busy_title": BUSY_TITLE, "busy_detail": BUSY_DETAIL,
        "summaries": _recent_summaries(data_dir, batches), "setup": setup_check(), "steps": HOW_IT_WORKS,
        "deleted": request.query_params.get("deleted") == "1",
    })


# --------------------------------------------------------------------------- #
# Uploads
# --------------------------------------------------------------------------- #


def _uploads(form, field_name: str = "files") -> list[UploadFile]:
    return [item for item in form.getlist(field_name) if isinstance(item, UploadFile) and item.filename]


def _expand(uploads: list[UploadFile]) -> tuple[list[tuple[str, object]], list[str]]:
    return validation.expand_uploads([(upload.filename or "", upload.file) for upload in uploads])


def _store(data_dir: DataDir, bid: str, files: list[tuple[str, object]], skipped: list[str]) -> None:
    validation.store_files(data_dir, bid, files)
    csv_name = next((name for name, _ in files if PurePosixPath(name).suffix.lower() == ".csv"), None)
    with data_dir.edit_batch(bid) as entry:
        entry["skipped_files"] = skipped
        if csv_name:
            entry["csv_name"] = csv_name
            if entry.get("name_auto"):
                entry["name"] = default_name(csv_name)
    _refresh_grouping(data_dir, bid)


def _refresh_grouping(data_dir: DataDir, bid: str) -> None:
    """After new files, preview the stored group notes again so the request matches them."""
    if not data_dir.group_notes_path(bid).is_file() or _read_request(data_dir, bid) is None:
        return
    try:
        service.preview_group_notes(data_dir, bid)
    except AppError:
        pass


def _sync_grouping(data_dir: DataDir, bid: str) -> None:
    """After a model change, preview the stored notes again when the request names another
    grouping model, so the user groups the documents again with the chosen model."""
    if not data_dir.group_notes_path(bid).is_file():
        return
    try:
        request = _read_request(data_dir, bid)
    except AppError:
        return
    if request is None or request.settings == model_choice.effective_grouper(data_dir.batch(bid)):
        return
    if worker.live_run(data_dir, bid) is not None:
        return
    try:
        service.preview_group_notes(data_dir, bid)
    except AppError:
        pass


async def _close(uploads: list[UploadFile]) -> None:
    for upload in uploads:
        await upload.close()


# --------------------------------------------------------------------------- #
# New batch
# --------------------------------------------------------------------------- #


@router.get("/batches/new")
def new_batch(request: Request):
    return render(request, "new_batch.html", {"name": ""})


@router.post("/batches")
async def create_batch(request: Request):
    data_dir = data(request)
    form = await request.form()
    name = form.get("name")
    name = name.strip() if isinstance(name, str) else ""
    uploads = _uploads(form)
    try:
        try:
            files, skipped = _expand(uploads)
            if not files:
                raise invalid("Choose your CSV and its files, a folder, or a zip file.", "Upload refused.")
            csv_name = next((item for item, _ in files if PurePosixPath(item).suffix.lower() == ".csv"), None)
            given = bool(name)
            bid = data_dir.create_batch(check_name(name) if given else default_name(csv_name), name_auto=not given)
        except AppError as error:
            return render(request, "new_batch.html", {"name": name, "error": error}, status_code=error.status_code)
        try:
            await run_in_threadpool(_store, data_dir, bid, files, skipped)
        except Exception as exc:
            error = classify(exc)
            return render(request, "batch_setup.html", _setup_context(data_dir, bid, error=error),
                          status_code=error.status_code)
    finally:
        await _close(uploads)
    return redirect(f"/batches/{bid}/setup")


# --------------------------------------------------------------------------- #
# Group notes state
# --------------------------------------------------------------------------- #


@dataclass
class GroupRow:
    unit_id: str
    firm: str
    titles: list[str]


@dataclass
class Grouping:
    # none | notes | previewed | resolving | failed | resolved | error
    state: str = "none"
    notes_lines: list[str] = field(default_factory=list)
    request: GroupingRequest | None = None
    approved: bool = False
    binding: GroupBinding | None = None
    error: str | None = None
    calls_used: int | None = None
    groups: list[GroupRow] = field(default_factory=list)
    units: int | None = None
    standalone: int | None = None

    @property
    def blocks_plan(self) -> bool:
        return self.state not in ("none", "resolved")

    @property
    def grouped_documents(self) -> int:
        return sum(len(row.titles) for row in self.groups)


def _read_request(data_dir: DataDir, bid: str) -> GroupingRequest | None:
    if not (data_dir.job_dir(bid) / "job.json").is_file():
        return None
    try:
        return read_grouping_request(JobStore(data_dir.job_dir(bid)), missing_ok=True)
    except Exception as exc:
        raise classify(exc) from exc


def _notes_lines(data_dir: DataDir, bid: str) -> list[str]:
    path = data_dir.group_notes_path(bid)
    if not path.is_file() or path.is_symlink():
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return []
    return [line.strip() for line in text.splitlines() if line.strip()]


def _grouping_calls(data_dir: DataDir, bid: str, request: GroupingRequest) -> int | None:
    try:
        calls = read_calls(JobStore(data_dir.job_dir(bid)), recover_outcomes=False)
    except Exception:
        return None
    return sum(call.scope == "grouping" and call.binding_sha256 == request.sha256 for call in calls)


def grouping_state(data_dir: DataDir, bid: str, record: dict) -> Grouping:
    """Where the batch's group notes stand: uploaded, previewed, resolving, failed or resolved."""
    grouping = Grouping(notes_lines=_notes_lines(data_dir, bid))
    try:
        request = _read_request(data_dir, bid)
    except AppError as error:
        grouping.state, grouping.error = "error", error.message or error.title
        return grouping
    if request is None:
        grouping.state = "notes" if grouping.notes_lines else "none"
        return grouping
    grouping.request = request
    entry = record.get("grouping") or {}
    grouping.approved = bool(entry.get("approved_at")) and entry.get("request_sha256") == request.sha256
    grouping.calls_used = _grouping_calls(data_dir, bid, request)
    if worker.live_run(data_dir, bid, operations=GROUP_OPERATIONS) is not None:
        grouping.state = "resolving"
        return grouping
    if not grouping.approved:
        grouping.state = "previewed"
        return grouping
    try:
        binding = verify_grouping(JobStore(data_dir.job_dir(bid)), request.manifest, request.notes)
        units = build_units(request.manifest, binding)
    except Exception as exc:
        outcome = worker.latest_outcome(data_dir, bid, operations=GROUP_OPERATIONS)
        if outcome and outcome.get("result") == "error" and outcome.get("error"):
            grouping.error = outcome["error"]
        else:
            grouping.error = str(exc) or type(exc).__name__
        grouping.state = "failed"
        return grouping
    sources = {source.source_id: source for source in request.manifest.sources}
    grouping.binding, grouping.state = binding, "resolved"
    grouping.units = len(units)
    for unit in units:
        if len(unit.source_ids) > 1:
            members = [sources[source_id] for source_id in unit.source_ids]
            grouping.groups.append(GroupRow(unit.unit_id, members[0].firm, [member.source for member in members]))
    grouping.standalone = grouping.units - len(grouping.groups)
    return grouping


# --------------------------------------------------------------------------- #
# Draft setup
# --------------------------------------------------------------------------- #


def _gpt_base_url() -> tuple[str | None, str | None]:
    """(base URL, None) from the server environment, or (None, the engine's refusal)."""
    raw = (os.environ.get(OPENAI_BASE_URL_ENV) or "").strip()
    if not raw:
        return OPENAI_API_URL, None
    try:
        return normalize_base_url(raw), None
    except ModelAccessError as exc:
        return None, str(exc)


def _plan_reason(report: validation.Report, grouping: Grouping) -> str | None:
    if report.blocking_count:
        count = report.blocking_count
        return f"Fix {count} problem{'s' if count != 1 else ''} above to continue."
    if grouping.blocks_plan:
        return RESOLVE_REASON
    return None


def _modes(record: dict) -> dict:
    access = record.get("model_access") or {}
    return {"claude": access.get("claude", "subscription"), "gpt": access.get("gpt", "subscription")}


def _setup_context(data_dir: DataDir, bid: str, *, error: AppError | None = None) -> dict:
    record = data_dir.batch(bid)
    report = validation.report_for(data_dir, bid)
    grouping = grouping_state(data_dir, bid, record)
    base_url, base_url_error = _gpt_base_url()
    modes = _modes(record)
    stages = model_choice.BATCH_STEPS + ((model_choice.GROUPER,) if grouping.state != "none" else ())
    return {
        "bid": bid, "record": record, "report": report, "grouping": grouping,
        "outputs": record.get("outputs", "results_and_spreadsheets"),
        "claude_access": modes["claude"], "gpt_access": modes["gpt"],
        "base_url": base_url, "base_url_error": base_url_error, "base_url_env": OPENAI_BASE_URL_ENV,
        "plan_reason": _plan_reason(report, grouping), "error": error,
        "grouping_line": model_choice.grouping_line(model_choice.effective_grouper(record)),
        "models": model_choice.model_choice(model_choice.batch_models(record)["steps"], stages, modes),
        "differs_line": model_choice.DIFFERS, "skipped": record.get("skipped_files") or [],
    }


def _draft(data_dir: DataDir, bid: str) -> dict | None:
    """The draft's registry record, or None once the plan is frozen."""
    valid_batch_id(bid)
    record = data_dir.batch(bid)
    return None if record.get("frozen_at") else record


@router.get("/batches/{bid}/setup")
def setup(request: Request, bid: str):
    data_dir = data(request)
    if _draft(data_dir, bid) is None:
        return redirect(f"/batches/{bid}")
    return render(request, "batch_setup.html", _setup_context(data_dir, bid))


@router.post("/batches/{bid}/files")
async def upload_files(request: Request, bid: str):
    data_dir = data(request)
    form = await request.form()
    uploads = _uploads(form)
    try:
        if _draft(data_dir, bid) is None:
            error = invalid("This batch has started, so its files can't change. Start a new batch.", "Upload refused.")
            return render(request, "error.html", {"error": error}, status_code=error.status_code)
        try:
            files, skipped = _expand(uploads)
            if not files:
                raise invalid("Choose at least one CSV, Markdown, PDF, HTML or zip file.", "Upload refused.")
            await run_in_threadpool(_store, data_dir, bid, files, skipped)
        except Exception as exc:
            error = classify(exc)
            return render(request, "batch_setup.html", _setup_context(data_dir, bid, error=error),
                          status_code=error.status_code)
    finally:
        await _close(uploads)
    return redirect(f"/batches/{bid}/setup")


def _choice(form, key: str, allowed, current: str, message: str) -> str:
    value = form.get(key)
    if value is None or value == "":
        return current
    if not isinstance(value, str) or value not in allowed:
        raise invalid(message)
    return value


def _save_choices(data_dir: DataDir, bid: str, form) -> None:
    """Save the name, outputs, model access and model choices (a preset sets every step)."""
    record = data_dir.batch(bid)
    modes = _modes(record)
    outputs = _choice(form, "outputs", OUTPUT_CHOICES, record.get("outputs", "results_and_spreadsheets"),
                      "Choose Results and spreadsheets or Results only.")
    claude = _choice(form, "claude_access", ACCESS_CHOICES, modes["claude"], "Choose Subscription or API.")
    gpt = _choice(form, "gpt_access", ACCESS_CHOICES, modes["gpt"], "Choose Subscription or API.")
    request_mode = _choice(form, "request_mode", REQUEST_MODES, record.get("request_mode", "baseline"),
                           "Choose baseline or optimized requests.")
    name, name_auto = record.get("name", ""), bool(record.get("name_auto"))
    submitted = form.get("name")
    if isinstance(submitted, str) and submitted.strip() and submitted.strip() != name:
        name, name_auto = check_name(submitted), False
    saved = model_choice.batch_models(record)["steps"]
    steps = model_choice.read_steps(form, model_choice.BATCH_STEPS + (model_choice.GROUPER,), saved,
                                    {"claude": claude, "gpt": gpt})
    with data_dir.edit_batch(bid) as entry:
        entry["name"], entry["name_auto"] = name, name_auto
        entry["outputs"] = outputs
        entry["request_mode"] = request_mode
        entry["model_access"] = {"claude": claude, "gpt": gpt}
        entry["models"] = {"steps": steps}


def _start_refusal(error: AppError) -> AppError:
    """A refusal to set up the batch: errors carry the service text under the title "Can't continue yet."."""
    if error.banner == "error":
        return AppError(error.kind, "Can't continue yet.", error.message or error.title, error.status_code)
    return error


@router.post("/batches/{bid}/plan")
async def build_plan(request: Request, bid: str):
    data_dir = data(request)
    form = await request.form()
    if _draft(data_dir, bid) is None:
        return redirect(f"/batches/{bid}")
    to_notes = form.get("return_to") == "group-notes"

    def refuse(error: AppError):
        error = _start_refusal(error)
        if to_notes:
            return render(request, "batch_group_notes.html", _notes_context(data_dir, bid, error=error),
                          status_code=error.status_code)
        return render(request, "batch_setup.html", _setup_context(data_dir, bid, error=error),
                      status_code=error.status_code)

    try:
        _save_choices(data_dir, bid, form)
        await run_in_threadpool(_sync_grouping, data_dir, bid)
        report = await run_in_threadpool(validation.report_for, data_dir, bid)
        reason = _plan_reason(report, grouping_state(data_dir, bid, data_dir.batch(bid)))
        if reason:
            raise invalid(reason, "Can't continue yet.")
        await run_in_threadpool(service.plan_batch, data_dir, bid)
    except Exception as exc:
        return refuse(classify(exc))
    return redirect(f"/batches/{bid}")


@router.post("/batches/{bid}/models")
async def update_models(request: Request, bid: str):
    """Save the setup choices and return to the models table (the buttons' path without JavaScript)."""
    data_dir = data(request)
    form = await request.form()
    if _draft(data_dir, bid) is None:
        return redirect(f"/batches/{bid}")
    try:
        _save_choices(data_dir, bid, form)
        await run_in_threadpool(_sync_grouping, data_dir, bid)
    except Exception as exc:
        error = classify(exc)
        return render(request, "batch_setup.html", _setup_context(data_dir, bid, error=error),
                      status_code=error.status_code)
    return redirect(f"/batches/{bid}/setup#models")


@router.post("/batches/{bid}/delete")
async def delete_batch(request: Request, bid: str):
    """Delete the batch, its files, results and summaries, then return home."""
    data_dir = data(request)
    await request.form()
    try:
        await run_in_threadpool(service.delete_batch, data_dir, valid_batch_id(bid))
    except AppError as error:
        if error.kind == "not_found":
            raise
        if data_dir.batch(bid).get("frozen_at"):
            from marketsrecon.app.routes_overview import render_overview
            return render_overview(request, bid, error=error)
        return render(request, "batch_setup.html", _setup_context(data_dir, bid, error=error),
                      status_code=error.status_code)
    return redirect("/?deleted=1")


# --------------------------------------------------------------------------- #
# Group notes
# --------------------------------------------------------------------------- #


def _notes_context(data_dir: DataDir, bid: str, *, error: AppError | None = None) -> dict:
    record = data_dir.batch(bid)
    report = validation.report_for(data_dir, bid)
    grouping = grouping_state(data_dir, bid, record)
    return {
        "bid": bid, "record": record, "report": report, "grouping": grouping, "error": error,
        "grouping_line": model_choice.grouping_line(model_choice.effective_grouper(record)),
        "plan_reason": _plan_reason(report, grouping),
    }


@router.get("/batches/{bid}/group-notes")
def group_notes(request: Request, bid: str):
    data_dir = data(request)
    if _draft(data_dir, bid) is None:
        return redirect(f"/batches/{bid}")
    return render(request, "batch_group_notes.html", _notes_context(data_dir, bid))


async def _notes_text(form) -> str | None:
    """The submitted notes as text; None when neither a file nor text was sent."""
    upload = form.get("notes")
    if isinstance(upload, UploadFile) and upload.filename:
        raw = await upload.read(MAX_NOTES_BYTES + 1)
        await upload.close()
    else:
        text = form.get("notes_text")
        if not isinstance(text, str) or not text.strip():
            return None
        raw = text.encode("utf-8")
    if len(raw) > MAX_NOTES_BYTES:
        raise invalid("Group notes must be at most 1 MB.", "Group notes refused.")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeError:
        raise invalid("Group notes must be UTF-8 text.", "Group notes refused.") from None
    if not text.strip() or "\x00" in text:
        raise invalid("Group notes are empty. Write one grouping instruction per line.", "Group notes refused.")
    return text


@router.post("/batches/{bid}/group-notes")
async def preview_notes(request: Request, bid: str):
    data_dir = data(request)
    form = await request.form()
    if _draft(data_dir, bid) is None:
        return redirect(f"/batches/{bid}")
    try:
        text = await _notes_text(form)
        if text is not None:
            data_dir.store_group_notes(bid, text)
        elif not data_dir.group_notes_path(bid).is_file():
            raise invalid("Choose a notes file or write the notes.", "Group notes refused.")
        await run_in_threadpool(service.preview_group_notes, data_dir, bid)
    except Exception as exc:
        error = classify(exc)
        return render(request, "batch_group_notes.html", _notes_context(data_dir, bid, error=error),
                      status_code=error.status_code)
    return redirect(f"/batches/{bid}/group-notes")


@router.post("/batches/{bid}/group-notes/remove")
async def remove_notes(request: Request, bid: str):
    data_dir = data(request)
    await request.form()
    if _draft(data_dir, bid) is None:
        return redirect(f"/batches/{bid}")
    try:
        await run_in_threadpool(service.remove_group_notes, data_dir, bid)
    except Exception as exc:
        error = classify(exc)
        return render(request, "batch_group_notes.html", _notes_context(data_dir, bid, error=error),
                      status_code=error.status_code)
    return redirect(f"/batches/{bid}/setup")


@router.post("/batches/{bid}/group-notes/approve")
async def approve_notes(request: Request, bid: str):
    data_dir = data(request)
    form = await request.form()
    if _draft(data_dir, bid) is None:
        return redirect(f"/batches/{bid}")
    sha = form.get("request_sha256")
    try:
        service.resolve_group_notes(data_dir, bid, sha if isinstance(sha, str) else "")
    except Exception as exc:
        error = classify(exc)
        return render(request, "batch_group_notes.html", _notes_context(data_dir, bid, error=error),
                      status_code=error.status_code)
    return redirect(f"/batches/{bid}/group-notes")
