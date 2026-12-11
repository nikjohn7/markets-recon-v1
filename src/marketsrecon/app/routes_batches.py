"""Home, new batch, draft setup, group notes and Build plan.

Form fields (stable; tests drive them):

    POST /batches                             name, files (repeatable file field)
    POST /batches/{bid}/files                 files (repeatable file field)
    POST /batches/{bid}/plan                  name, outputs, claude_access, gpt_access, return_to, and the
                                              model fields below (all optional; missing ones keep the saved
                                              draft choices)
    POST /batches/{bid}/models                name, outputs, claude_access, gpt_access and the model fields
                                              below; saves them, refreshes the model lists and returns to setup
    POST /batches/{bid}/group-notes           notes (file) or notes_text (text); neither re-previews
                                              the stored notes
    POST /batches/{bid}/group-notes/approve   request_sha256

`outputs` is "results_and_spreadsheets" or "results_only"; `claude_access`
and `gpt_access` are "subscription" or "api". The model fields are
`model_profile` ("production" or "custom"), `all_family` ("claude" or "gpt",
from the All Claude and All GPT buttons), and per step stage `S`
(`analyze`, `checker`, `arbiter`, `quote_visual`, `evidence`, `reconcile`,
`grouper`): `family_S`, `model_S`, `effort_S` and `shown_family_S` (see
`model_choice`). Every POST also carries `csrf_token`.
"""
from __future__ import annotations

import os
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
from marketsrecon.batch_plan import BatchError, GroupBinding, build_units
from marketsrecon.batch_store import JobStore
from marketsrecon.model_access import ModelAccessError, normalize_base_url

from marketsrecon.app import model_choice, service, validation, worker
from marketsrecon.app.errors import BUSY_DETAIL, BUSY_TITLE, AppError, classify, invalid
from marketsrecon.app.storage import ACCESS_CHOICES, OUTPUT_CHOICES, DataDir, valid_batch_id
from marketsrecon.app.web import data, redirect, render

router = APIRouter()

SOURCE_FILE_SUFFIXES = frozenset({".csv", ".md", ".markdown", ".pdf"})
MAX_NOTES_BYTES = 1024 * 1024
GROUP_OPERATIONS = ("group_resolve",)
BUSY_KINDS = frozenset({"busy", "batch_busy", "summary_running"})
RESOLVE_REASON = "Resolve the group notes, or remove them, to build the plan."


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
    units: int | None = None
    documents: int | None = None
    progress: tuple[int, int] | None = None
    results: int | None = None
    needs_review: int | None = None
    failures: int | None = None
    summaries: str | None = None
    job_id: str | None = None
    error: AppError | None = None
    busy: bool = False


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


def _job_id(data_dir: DataDir, bid: str) -> str | None:
    try:
        state = JobStore(data_dir.job_dir(bid)).read_state(missing_ok=True)
    except Exception:
        return None
    return state.job_id if state else None


def _home_row(data_dir: DataDir, bid: str, record: dict) -> HomeRow:
    href = f"/batches/{bid}" if record.get("frozen_at") else f"/batches/{bid}/setup"
    row = HomeRow(bid, record.get("name", ""), record.get("created_at"), href)
    try:
        _, _, view = service.view_batch(data_dir, bid)
    except Exception as exc:
        error = classify(exc)
        if error.kind in BUSY_KINDS:
            last = _LAST_KNOWN.get(bid)
            if last is not None:
                return HomeRow(**{**last.__dict__, "name": row.name, "href": href, "busy": True})
            row.busy = True
            return row
        row.job_id = _job_id(data_dir, bid)
        row.kind = "old_plan" if error.kind == "old_plan" else "error"
        row.error = error
        return row

    row.label, row.colour = view.label, view.colour
    if view.state == "draft":
        row.line = view.line
    elif view.label in ("Failed", "Interrupted"):
        row.line = view.line
    if view.units:
        row.units, row.documents = view.units, view.documents
    has_run = view.state not in ("draft", "queued")
    if has_run and view.units:
        row.progress = (view.units_done, view.units)
        row.failures = view.failed_documents
    if view.outputs_ready:
        if "reconcile" in view.outputs:
            row.results, row.needs_review = _result_counts(data_dir, bid)
        count = len(record.get("summaries") or {})
        row.summaries = "None" if count == 0 else f"{count} run" + ("s" if count != 1 else "")
    _LAST_KNOWN[bid] = row
    return row


@router.get("/")
def home(request: Request):
    data_dir = data(request)
    rows = [_home_row(data_dir, bid, record) for bid, record in data_dir.batches()]
    busy_rows = [row for row in rows if row.busy]
    return render(request, "home.html", {
        "rows": rows, "busy_rows": busy_rows, "busy_title": BUSY_TITLE, "busy_detail": BUSY_DETAIL,
    })


# --------------------------------------------------------------------------- #
# Uploads
# --------------------------------------------------------------------------- #


def _file_name(upload: UploadFile) -> str:
    return PurePosixPath((upload.filename or "").replace(validation.BACKSLASH, "/")).name


def _uploads(form, field_name: str = "files") -> list[UploadFile]:
    return [item for item in form.getlist(field_name) if isinstance(item, UploadFile) and item.filename]


def _check_uploads(uploads: list[UploadFile]) -> list[tuple[str, UploadFile]]:
    """(file name, upload) pairs; refuses other file types, hidden names and more than one CSV."""
    pairs, refused = [], []
    for upload in uploads:
        name = _file_name(upload)
        if not name or name.startswith(".") or "\x00" in name or len(name) > 255 \
                or PurePosixPath(name).suffix.lower() not in SOURCE_FILE_SUFFIXES:
            refused.append(name or "(no name)")
        else:
            pairs.append((name, upload))
    if refused:
        raise invalid(f"These files cannot be uploaded: {', '.join(refused)}. "
                      "Use one source CSV (.csv) and Markdown (.md, .markdown) and PDF (.pdf) files.",
                      "Upload refused.")
    if sum(PurePosixPath(name).suffix.lower() == ".csv" for name, _ in pairs) > 1:
        raise invalid("A batch has one source CSV. Upload one .csv file.", "Upload refused.")
    return pairs


def _store(data_dir: DataDir, bid: str, pairs: list[tuple[str, UploadFile]]) -> None:
    validation.store_files(data_dir, bid, [(name, upload.file) for name, upload in pairs])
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
    group resolution model, so the operator approves the request with the chosen model."""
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
    name = name if isinstance(name, str) else ""
    uploads = _uploads(form)
    try:
        try:
            pairs = _check_uploads(uploads)
            bid = data_dir.create_batch(name)
        except AppError as error:
            return render(request, "new_batch.html", {"name": name, "error": error}, status_code=error.status_code)
        try:
            await run_in_threadpool(_store, data_dir, bid, pairs)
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
        return f"Fix {count} blocking issue{'s' if count != 1 else ''} to build the plan."
    if grouping.blocks_plan:
        return RESOLVE_REASON
    return None


def _setup_context(data_dir: DataDir, bid: str, *, error: AppError | None = None) -> dict:
    record = data_dir.batch(bid)
    report = validation.report_for(data_dir, bid)
    grouping = grouping_state(data_dir, bid, record)
    base_url, base_url_error = _gpt_base_url()
    access = record.get("model_access") or {}
    modes = {"claude": access.get("claude", "subscription"), "gpt": access.get("gpt", "subscription")}
    models = model_choice.batch_models(record)
    stages = model_choice.BATCH_STEPS + ((model_choice.GROUPER,) if grouping.state != "none" else ())
    return {
        "bid": bid, "record": record, "report": report, "grouping": grouping,
        "outputs": record.get("outputs", "results_and_spreadsheets"),
        "claude_access": modes["claude"], "gpt_access": modes["gpt"],
        "base_url": base_url, "base_url_error": base_url_error, "base_url_env": OPENAI_BASE_URL_ENV,
        "plan_reason": _plan_reason(report, grouping), "error": error,
        "grouping_line": model_choice.grouping_line(model_choice.effective_grouper(record)),
        "models": model_choice.model_choice(models["profile"], models["steps"], stages, modes),
        "differs_line": model_choice.DIFFERS,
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
            error = invalid("The plan is frozen. Files cannot change; create a new batch.", "Upload refused.")
            return render(request, "error.html", {"error": error}, status_code=error.status_code)
        try:
            pairs = _check_uploads(uploads)
            if not pairs:
                raise invalid("Choose at least one file to upload.", "Upload refused.")
            await run_in_threadpool(_store, data_dir, bid, pairs)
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


def _save_choices(data_dir: DataDir, bid: str, form, *, refresh: bool = False) -> None:
    """Save the name, outputs, model access and model choices; `refresh` resets models that no longer
    suit their family's access mode (Update models)."""
    record = data_dir.batch(bid)
    access = record.get("model_access") or {}
    outputs = _choice(form, "outputs", OUTPUT_CHOICES, record.get("outputs", "results_and_spreadsheets"),
                      "Choose Results and spreadsheets or Results only.")
    claude = _choice(form, "claude_access", ACCESS_CHOICES, access.get("claude", "subscription"),
                     "Model access must be Subscription or API.")
    gpt = _choice(form, "gpt_access", ACCESS_CHOICES, access.get("gpt", "subscription"),
                  "Model access must be Subscription or API.")
    name = form.get("name")
    if isinstance(name, str) and name.strip():
        name = name.strip()
        if len(name) > 200 or any(ord(char) < 32 for char in name):
            raise invalid("Enter a batch name of up to 200 characters.")
    else:
        name = record.get("name", "")
    saved = model_choice.batch_models(record)
    profile = model_choice.read_profile(form, saved["profile"])
    steps = dict(saved["steps"])
    if profile == model_choice.CUSTOM:
        steps.update(model_choice.read_steps(
            form, model_choice.BATCH_STEPS + (model_choice.GROUPER,), saved["steps"],
            {"claude": claude, "gpt": gpt}, refresh=refresh))
    with data_dir.edit_batch(bid) as entry:
        entry["name"] = name
        entry["outputs"] = outputs
        entry["model_access"] = {"claude": claude, "gpt": gpt}
        entry["models"] = {"profile": profile, "steps": steps}


def _plan_refusal(error: AppError) -> AppError:
    """A Build plan refusal: errors carry the service text under the title "Build plan refused."."""
    if error.banner == "error":
        return AppError(error.kind, "Build plan refused.", error.message or error.title, error.status_code)
    return error


@router.post("/batches/{bid}/plan")
async def build_plan(request: Request, bid: str):
    data_dir = data(request)
    form = await request.form()
    if _draft(data_dir, bid) is None:
        return redirect(f"/batches/{bid}")
    to_notes = form.get("return_to") == "group-notes"

    def refuse(error: AppError):
        error = _plan_refusal(error)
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
            raise invalid(reason, "Build plan refused.")
        await run_in_threadpool(service.plan_batch, data_dir, bid)
    except Exception as exc:
        return refuse(classify(exc))
    return redirect(f"/batches/{bid}")


@router.post("/batches/{bid}/models")
async def update_models(request: Request, bid: str):
    """Save the setup choices and return to setup, so each step lists its family's models."""
    data_dir = data(request)
    form = await request.form()
    if _draft(data_dir, bid) is None:
        return redirect(f"/batches/{bid}")
    try:
        _save_choices(data_dir, bid, form, refresh=True)
        await run_in_threadpool(_sync_grouping, data_dir, bid)
    except Exception as exc:
        error = classify(exc)
        return render(request, "batch_setup.html", _setup_context(data_dir, bid, error=error),
                      status_code=error.status_code)
    return redirect(f"/batches/{bid}/setup#models")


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
