"""Upload placement and the check shown before a batch starts.

The engine's `batch_plan.freeze_manifest` stops at the first bad row. This
module reads every row with the same column aliases and rules and lists every
problem in plain words, so the user can fix them all at once. When no row
has a problem that must be fixed, `freeze_manifest` itself runs as the
authoritative check, and its refusal is reported as a problem.

Uploads. The user sends one CSV and its files together: chosen one by one,
as a dropped folder or as one `.zip`. Files are matched to the CSV by file
name, so any folders are ignored. The CSV is stored as `intake/uploaded.csv`;
every other file is kept in `intake/uploads/` by its file name.

After every upload, `prepare` writes `intake/sources.csv`, the CSV the plan
freezes. It is the uploaded CSV with one change: HTML files become PDFs. An
`.html` or `.htm` file named in pdf_file, or uploaded with the same name as a
row's Markdown file while pdf_file is blank, is rendered to PDF once with the
engine's print-to-PDF function (`ingest.print_url_to_pdf`) and becomes the
row's paired PDF. An HTML file named in local_file is rendered the same way
and read as a PDF source. Rendered PDFs are stored in `intake/rendered/`, and
`intake/rendered.json` records each one: the HTML file's name and SHA-256,
the PDF's path, when it was rendered, images that failed to load, or why
rendering failed. A file is rendered again only when its HTML changes. Each
upload the CSV names is then copied to the relative path the CSV gives
(`local_file`, `pdf_file`), so the CSV's paths resolve.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import secrets
import shutil
import threading
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from marketsrecon import ingest
from marketsrecon.batch_plan import BatchError, FrozenManifest, build_units, freeze_manifest

from marketsrecon.app.errors import invalid
from marketsrecon.app.storage import DataDir, SOURCE_CSV, now_iso, read_json, write_json

UPLOADS = "uploads"
UPLOADED_CSV = "uploaded.csv"
RENDERED = "rendered"
RENDER_RECORD = "rendered.json"
PDF_SUFFIXES = frozenset({".pdf"})
HTML_SUFFIXES = frozenset({".html", ".htm"})
DOCUMENT_SUFFIXES = ingest.MARKDOWN_SUFFIXES | PDF_SUFFIXES | HTML_SUFFIXES
USABLE_SUFFIXES = DOCUMENT_SUFFIXES | {".csv"}
REQUIRED_COLUMNS = ("firm", "source", "url", "local_file")
NO_DATE = "No date. If two documents from the same firm disagree, the newer one can't be picked."
NO_PDF = "No PDF. Views shown only in charts or tables can't be checked against the pages."
BACKSLASH = chr(92)
MAX_ZIP_ENTRIES = 5000
MAX_ZIP_BYTES = 4 * 1024 * 1024 * 1024
BLANK_PAGE_URL = "about:blank"


def render_html(html_path: Path, url: str, pdf_path: Path) -> tuple[str, ...]:
    """Render a saved HTML file to PDF with the engine's print-to-PDF; returns images that failed to load."""
    return tuple(ingest.print_url_to_pdf(url or BLANK_PAGE_URL, pdf_path, saved_html=html_path) or ())


# --------------------------------------------------------------------------- #
# Report structures
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Place:
    """A CSV row (the header is row 1), with its firm and title."""

    row: int
    firm: str = ""
    title: str = ""

    @property
    def text(self) -> str:
        return " · ".join([f"Row {self.row}", *(part for part in (self.firm, self.title) if part)])


@dataclass
class Issue:
    """One problem to fix or one thing to check. `code` holds a file name shown in monospace."""

    level: str  # "blocking" (must be fixed) or "warning" (worth checking)
    message: str
    code: str | None = None
    next_step: str | None = None
    places: list[Place] = field(default_factory=list)
    # Extra names shown in monospace after the first (unused uploads).
    names: list[str] = field(default_factory=list)

    @property
    def prefix(self) -> str:
        return "Must fix:" if self.level == "blocking" else "Check:"


@dataclass(frozen=True)
class SourceRow:
    """One row of the CSV as the table shows it."""

    row: int
    firm: str
    date: str
    title: str
    document: str  # "Markdown", "PDF from HTML", "Missing" or "—"
    pdf: str  # "Found", "From HTML", "Missing" or "—"
    group: str  # "1 of 2" or "—"


@dataclass
class Report:
    """The check of a draft batch."""

    csv_present: bool = False
    csv_name: str | None = None
    csv_rows: int = 0
    rows: list[SourceRow] = field(default_factory=list)
    blocking: list[Issue] = field(default_factory=list)
    warnings: list[Issue] = field(default_factory=list)
    has_group_column: bool = False
    documents: int = 0
    units: int | None = None
    standalone: int | None = None
    companion_groups: int = 0
    grouped_documents: int = 0
    uploaded_markdown: int = 0
    uploaded_pdfs: int = 0
    uploaded_html: int = 0
    rendered: int = 0
    manifest: FrozenManifest | None = None

    @property
    def issues(self) -> list[Issue]:
        return [*self.blocking, *self.warnings]

    @property
    def blocking_count(self) -> int:
        return len(self.blocking)

    @property
    def warning_count(self) -> int:
        return sum(max(1, len(issue.places)) for issue in self.warnings)

    @property
    def ready(self) -> bool:
        return self.csv_present and not self.blocking and self.manifest is not None


# --------------------------------------------------------------------------- #
# Upload expansion: files chosen one by one, a dropped folder or a .zip
# --------------------------------------------------------------------------- #


def file_name(raw: str | None) -> str:
    """The base name of an uploaded file; browsers may send a folder path for a dropped folder."""
    return PurePosixPath((raw or "").replace(BACKSLASH, "/")).name


def _usable(name: str) -> bool:
    return bool(name) and not name.startswith(".") and "\x00" not in name and len(name) <= 255 \
        and PurePosixPath(name).suffix.lower() in USABLE_SUFFIXES


def expand_uploads(uploads: list[tuple[str, object]]) -> tuple[list[tuple[str, object]], list[str]]:
    """(file name, file object) pairs to store, and the names of files that are not used.

    A `.zip` is opened and its files taken by name; its folders are ignored.
    Hidden files are left out without notice. Refuses more than one CSV, two
    different files with the same name, and an unreadable or oversized zip.
    """
    files: list[tuple[str, object]] = []
    skipped: list[str] = []
    for raw_name, handle in uploads:
        name = file_name(raw_name)
        if not name or name.startswith("."):
            continue
        if PurePosixPath(name).suffix.lower() == ".zip":
            files.extend(_zip_members(name, handle, skipped))
        elif _usable(name):
            files.append((name, handle))
        else:
            skipped.append(name)
    counts = Counter(name for name, _ in files)
    repeated = sorted(name for name, count in counts.items() if count > 1)
    if repeated:
        raise invalid(f"More than one file is named {', '.join(repeated)}. Files are matched to the CSV by name, "
                      "so rename one of them and its entry in the CSV.", "Upload refused.")
    csvs = sorted(name for name, _ in files if PurePosixPath(name).suffix.lower() == ".csv")
    if len(csvs) > 1:
        raise invalid(f"Upload one CSV. This upload has {len(csvs)}: {', '.join(csvs)}.", "Upload refused.")
    return files, sorted(set(skipped))


def _zip_members(zip_name: str, handle, skipped: list[str]) -> list[tuple[str, object]]:
    try:
        archive = zipfile.ZipFile(handle)
        entries = [info for info in archive.infolist() if not info.is_dir()]
    except (zipfile.BadZipFile, OSError, ValueError):
        raise invalid(f"{zip_name} can't be opened as a zip file.", "Upload refused.") from None
    if len(entries) > MAX_ZIP_ENTRIES or sum(info.file_size for info in entries) > MAX_ZIP_BYTES:
        raise invalid(f"{zip_name} is too large. Upload at most {MAX_ZIP_ENTRIES:,} files and "
                      f"{MAX_ZIP_BYTES // 1024 ** 3} GB.", "Upload refused.")
    members = []
    for info in entries:
        parts = PurePosixPath(info.filename.replace(BACKSLASH, "/")).parts
        name = parts[-1] if parts else ""
        if not name or any(part.startswith(".") or part == "__MACOSX" for part in parts):
            continue
        if info.flag_bits & 0x1:
            raise invalid(f"{zip_name} is password-protected. Upload a zip without a password.", "Upload refused.")
        if _usable(name) and PurePosixPath(name).suffix.lower() != ".zip":
            members.append((name, _ZipMember(archive, info)))
        else:
            skipped.append(name)
    return members


class _ZipMember:
    """A zip entry opened on first read, so a large upload holds one entry open at a time."""

    def __init__(self, archive: zipfile.ZipFile, info: zipfile.ZipInfo):
        self.archive, self.info, self.handle = archive, info, None

    def read(self, size: int = -1) -> bytes:
        if self.handle is None:
            self.handle = self.archive.open(self.info)
        data = self.handle.read(size)
        if not data:
            self.handle.close()
        return data


# --------------------------------------------------------------------------- #
# Paths named in the CSV
# --------------------------------------------------------------------------- #


def safe_relative(raw: str) -> tuple[str | None, str | None]:
    """(normalized relative POSIX path, None) or (None, reason) for a CSV file path."""
    text = raw.strip()
    if not text:
        return None, "empty"
    if "\x00" in text:
        return None, "The path contains a hidden control character."
    if BACKSLASH in text:
        return None, "Use forward slashes (/) in file paths."
    if text.startswith(("/", "~")) or (len(text) > 1 and text[0].isalpha() and text[1] == ":"):
        return None, "Give the path relative to the CSV, or just the file name."
    path = PurePosixPath(text)
    if any(part == ".." for part in path.parts):
        return None, "Give the path relative to the CSV, without '..'."
    if not path.parts or any(part.startswith(".") for part in path.parts):
        return None, "Hidden files and folders can't be used."
    return path.as_posix(), None


def _decode(raw: bytes) -> str:
    return raw.decode("utf-8-sig")


def _columns(fieldnames) -> tuple[dict[str, str], list[str]]:
    """Canonical field -> header, using the engine's aliases; plus duplicate-column errors."""
    columns: dict[str, str] = {}
    duplicates: list[str] = []
    for header in fieldnames or ():
        key = "group" if (header or "").strip().lower() == "group" else ingest._match_header_alias(header)
        if key is None:
            continue
        if key in columns:
            duplicates.append(key)
        else:
            columns[key] = header
    return columns, duplicates


def referenced_paths(csv_path: Path) -> list[str]:
    """Every safe relative path the CSV names in local_file or pdf_file (for placement)."""
    try:
        text = _decode(csv_path.read_bytes())
        reader = csv.DictReader(io.StringIO(text, newline=""))
        columns, _ = _columns(reader.fieldnames)
        paths = []
        for row in reader:
            for key in ("local_file", "pdf_file"):
                header = columns.get(key)
                value = row.get(header) if header else None
                if isinstance(value, str) and value.strip():
                    relative, _ = safe_relative(value)
                    if relative:
                        paths.append(relative)
        return paths
    except (OSError, UnicodeError, csv.Error, ValueError):
        return []


# --------------------------------------------------------------------------- #
# Upload placement and HTML rendering
# --------------------------------------------------------------------------- #


_PLACE_LOCK = threading.Lock()


def holding_dir(data: DataDir, bid: str) -> Path:
    return data.intake_dir(bid) / UPLOADS


def held_files(data: DataDir, bid: str) -> list[str]:
    """File names in the upload holding area, sorted."""
    folder = holding_dir(data, bid)
    if not folder.is_dir():
        return []
    return sorted(
        path.name for path in folder.iterdir()
        if path.is_file() and not path.is_symlink() and not path.name.startswith(".")
    )


def place_uploads(data: DataDir, bid: str) -> None:
    """Copy each held upload to every path sources.csv names with the same file name."""
    csv_path = data.source_csv(bid)
    if not csv_path.is_file():
        return
    held = set(held_files(data, bid))
    folder = holding_dir(data, bid)
    for relative in dict.fromkeys(referenced_paths(csv_path)):
        name = PurePosixPath(relative).name
        if name not in held or relative == f"{UPLOADS}/{name}":
            continue
        target = data.intake_dir(bid) / relative
        source = folder / name
        try:
            current, held_stat = target.lstat(), source.stat()
            if target.is_file() and not target.is_symlink() and current.st_size == held_stat.st_size \
                    and current.st_mtime_ns >= held_stat.st_mtime_ns:
                continue
        except OSError:
            pass
        with source.open("rb") as handle:
            data.store_upload(bid, relative, handle)


def store_files(data: DataDir, bid: str, files: list[tuple[str, object]]) -> list[str]:
    """Store uploaded (file name, file object) pairs, then prepare sources.csv; returns the stored names.

    The CSV becomes `intake/uploaded.csv`; every other file goes to the holding area.
    """
    stored = []
    for name, handle in files:
        if PurePosixPath(name).suffix.lower() == ".csv":
            data.store_upload(bid, UPLOADED_CSV, handle)
        else:
            data.store_upload(bid, f"{UPLOADS}/{name}", handle)
        stored.append(name)
    prepare(data, bid)
    return stored


def render_records(data: DataDir, bid: str) -> dict:
    """HTML file name -> its rendering record (see the module docstring)."""
    try:
        records = read_json(data.intake_dir(bid) / RENDER_RECORD)
    except (OSError, ValueError):
        return {}
    return records if isinstance(records, dict) else {}


def _sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _rendered_pdf(data: DataDir, bid: str, html_name: str, url: str, records: dict) -> str | None:
    """The intake path of `html_name` rendered to PDF, rendering it if needed; None if it failed."""
    source = holding_dir(data, bid) / html_name
    relative = f"{RENDERED}/{html_name}.pdf"
    target = data.intake_dir(bid) / relative
    digest = _sha256(source)
    record = records.get(html_name)
    if isinstance(record, dict) and record.get("html_sha256") == digest:
        if record.get("error"):
            return None
        if record.get("pdf") == relative and target.is_file() and not target.is_symlink():
            return relative
    folder = data.intake_dir(bid) / RENDERED
    folder.mkdir(mode=0o700, exist_ok=True)
    scratch = folder / f".render-{secrets.token_hex(6)}"
    scratch.mkdir(mode=0o700)
    try:
        missing = render_html(source, url, scratch / "page.pdf")
        with (scratch / "page.pdf").open("rb") as handle:
            data.store_upload(bid, relative, handle)
        records[html_name] = {"html_sha256": digest, "pdf": relative, "url": url, "rendered_at": now_iso(),
                              "missing_images": list(missing), "error": None}
        return relative
    except Exception as exc:  # noqa: BLE001 - the reason is shown on the row
        records[html_name] = {"html_sha256": digest, "pdf": None, "url": url, "rendered_at": now_iso(),
                              "missing_images": [], "error": str(exc).splitlines()[0][:300] if str(exc)
                              else type(exc).__name__}
        return None
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def prepare(data: DataDir, bid: str) -> None:
    """Render the HTML files the uploaded CSV uses, write sources.csv and place the uploads."""
    uploaded = data.intake_dir(bid) / UPLOADED_CSV
    with _PLACE_LOCK:
        if uploaded.is_file() and not uploaded.is_symlink():
            _write_sources(data, bid, uploaded)
        place_uploads(data, bid)


def _write_sources(data: DataDir, bid: str, uploaded: Path) -> None:
    raw = uploaded.read_bytes()
    try:
        reader = csv.DictReader(io.StringIO(_decode(raw), newline=""), strict=True)
        header = list(reader.fieldnames or ())
        rows = list(reader)
    except (UnicodeError, csv.Error):
        content = raw  # The check reports the unreadable CSV from sources.csv.
    else:
        columns, duplicates = _columns(header)
        content = raw
        if "local_file" in columns and not duplicates and all(None not in row for row in rows):
            changed = _swap_html(data, bid, columns, header, rows)
            if changed:
                buffer = io.StringIO(newline="")
                writer = csv.DictWriter(buffer, fieldnames=header, lineterminator="\n")
                writer.writeheader()
                writer.writerows(rows)
                content = buffer.getvalue().encode("utf-8")
    target = data.source_csv(bid)
    try:
        if target.is_file() and not target.is_symlink() and target.read_bytes() == content:
            return
    except OSError:
        pass
    data.store_upload(bid, SOURCE_CSV, io.BytesIO(content))


def _swap_html(data: DataDir, bid: str, columns: dict, header: list[str], rows: list[dict]) -> bool:
    """Point each row's HTML file at its rendered PDF, in place; returns whether any row changed."""
    held = {name for name in held_files(data, bid)}
    html_held = {name for name in held if PurePosixPath(name).suffix.lower() in HTML_SUFFIXES}
    if not html_held:
        return False
    records = render_records(data, bid)
    before = json.dumps(records, sort_keys=True)
    local_key, pdf_key, url_key = columns["local_file"], columns.get("pdf_file"), columns.get("url")
    changed = False
    for row in rows:
        url = (row.get(url_key) or "").strip() if url_key else ""
        url = url if url.startswith(("http://", "https://")) else ""
        local = (row.get(local_key) or "").strip()
        pdf = (row.get(pdf_key) or "").strip() if pdf_key else ""
        for key, value in ((local_key, local), (pdf_key, pdf)):
            name = PurePosixPath(value.replace(BACKSLASH, "/")).name if value else ""
            if key and name in html_held and PurePosixPath(name).suffix.lower() in HTML_SUFFIXES:
                rendered = _rendered_pdf(data, bid, name, url, records)
                if rendered:
                    row[key] = rendered
                    changed = True
        # An HTML file with the Markdown file's name, uploaded beside it, is the row's PDF.
        if not pdf and PurePosixPath(local).suffix.lower() in ingest.MARKDOWN_SUFFIXES:
            stem = PurePosixPath(local.replace(BACKSLASH, "/")).stem
            companion = next((name for name in sorted(html_held) if PurePosixPath(name).stem == stem), None)
            if companion:
                rendered = _rendered_pdf(data, bid, companion, url, records)
                if pdf_key is None:
                    pdf_key = "pdf_file"
                    header.append(pdf_key)
                    for other in rows:
                        other.setdefault(pdf_key, "")
                # A failed rendering keeps the HTML name, so the check blocks the row instead of
                # proceeding with the Markdown alone.
                row[pdf_key] = rendered or companion
                changed = True
    if json.dumps(records, sort_keys=True) != before:
        write_json(data.intake_dir(bid) / RENDER_RECORD, records)
    return changed


# --------------------------------------------------------------------------- #
# Report
# --------------------------------------------------------------------------- #


def _strip_root(message: str, root: Path) -> str:
    """Engine messages name absolute paths; show them relative to the batch's intake."""
    for prefix in (str(root.resolve()), str(root)):
        message = message.replace(prefix + "/", "").replace(prefix, "intake")
    return message


def _file_present(intake: Path, relative: str) -> bool:
    path = intake / relative
    try:
        return path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(intake.resolve())
    except OSError:
        return False


class _Collector:
    def __init__(self) -> None:
        self.blocking: list[Issue] = []
        self.grouped: dict[str, Issue] = {}

    def block(self, message: str, *, code: str | None = None, next_step: str | None = None) -> None:
        self.blocking.append(Issue("blocking", message, code, next_step))

    def warn(self, key: str, message: str, place: Place | None = None) -> None:
        issue = self.grouped.setdefault(key, Issue("warning", message))
        if place:
            issue.places.append(place)


KIND_WORDS = {"markdown": "Markdown file", "pdf": "PDF", "html": "HTML file"}


def _kind(relative: str) -> str:
    suffix = PurePosixPath(relative).suffix.lower()
    return "pdf" if suffix in PDF_SUFFIXES else "html" if suffix in HTML_SUFFIXES else "markdown"


def _check_file(
    collect: _Collector, intake: Path, raw: str, row: int, *, column: str, suffixes: frozenset[str],
    renders: dict,
) -> tuple[str | None, bool]:
    """Check one named file; returns (relative path or None, found)."""
    relative, reason = safe_relative(raw)
    where = "the document column (local_file)" if column == "local_file" else "the PDF column (pdf_file)"
    if relative is None:
        collect.block(f"Row {row}: the file path in {where} can't be used:", code=raw.strip(),
                      next_step=f"{reason} Fix row {row} in the CSV and upload it again.")
        return None, False
    if PurePosixPath(relative).suffix.lower() not in suffixes:
        allowed = "a Markdown (.md), PDF or HTML file" if column == "local_file" else "a PDF or HTML file"
        collect.block(f"Row {row}: {where} must name {allowed}:", code=relative,
                      next_step=f"Fix row {row} in the CSV and upload it again.")
        return relative, False
    name = PurePosixPath(relative).name
    if _kind(relative) == "html":
        # A rendered HTML file is named by its PDF in sources.csv; any other failed or was not uploaded.
        record = renders.get(name)
        if isinstance(record, dict) and record.get("error"):
            collect.block(f"Row {row}: the HTML file couldn't be turned into a PDF:", code=name,
                          next_step=f"{record['error']}. Save the page again, or use a PDF of it instead.")
        else:
            collect.block(f"Row {row}: the HTML file named in the CSV wasn't uploaded:", code=name,
                          next_step=f"Add it to your upload, or fix row {row} in the CSV.")
        return relative, False
    if not _file_present(intake, relative):
        collect.block(f"Row {row}: the {KIND_WORDS[_kind(relative)]} named in the CSV wasn't uploaded:", code=name,
                      next_step=f"Add it to your upload, or fix row {row} in the CSV.")
        return relative, False
    return relative, True


_CACHE: dict[str, tuple[tuple, Report]] = {}
_CACHE_LOCK = threading.Lock()


def _signature(data: DataDir, bid: str) -> tuple:
    intake = data.intake_dir(bid)
    entries = []
    if intake.is_dir():
        for path in intake.rglob("*"):
            try:
                info = path.lstat()
            except OSError:
                continue
            entries.append((path.relative_to(intake).as_posix(), info.st_size, info.st_mtime_ns, info.st_mode))
    return tuple(sorted(entries))


def report_for(data: DataDir, bid: str) -> Report:
    """The check, reused while the batch's intake files are unchanged."""
    signature = _signature(data, bid)
    with _CACHE_LOCK:
        cached = _CACHE.get(bid)
    if cached is not None and cached[0] == signature:
        return cached[1]
    report = build_report(data, bid)
    with _CACHE_LOCK:
        _CACHE[bid] = (signature, report)
    return report


def build_report(data: DataDir, bid: str) -> Report:
    """Read every row of the batch's CSV and list every problem."""
    report = Report()
    intake = data.intake_dir(bid)
    held = held_files(data, bid)
    renders = render_records(data, bid)
    rendered_pdfs = {record.get("pdf"): name for name, record in renders.items()
                     if isinstance(record, dict) and record.get("pdf")}
    for name in held:
        kind = _kind(name)
        if kind == "pdf":
            report.uploaded_pdfs += 1
        elif kind == "html":
            report.uploaded_html += 1
        elif PurePosixPath(name).suffix.lower() in ingest.MARKDOWN_SUFFIXES:
            report.uploaded_markdown += 1

    collect = _Collector()
    csv_path = data.source_csv(bid)
    if not csv_path.is_file():
        collect.block("No CSV uploaded yet.", next_step="Add the CSV that lists your documents to the upload.")
        report.blocking = collect.blocking
        return report
    report.csv_present = True

    try:
        text = _decode(csv_path.read_bytes())
    except (OSError, UnicodeError):
        collect.block("The CSV can't be read.", next_step="Save it as \"CSV UTF-8\" and upload it again.")
        report.blocking = collect.blocking
        return report

    reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
    try:
        fieldnames = reader.fieldnames
    except csv.Error:
        collect.block("The CSV can't be read.", next_step="Check that it is a comma-separated file and upload it again.")
        report.blocking = collect.blocking
        return report
    columns, duplicates = _columns(fieldnames)
    for key in duplicates:
        collect.block(f"The CSV has more than one {key} column.", next_step="Keep one column for each field.")
    missing = [key for key in REQUIRED_COLUMNS if key not in columns]
    if missing:
        collect.block(f"The CSV is missing these columns: {', '.join(missing)}.",
                      next_step="The CSV needs the columns firm, source (the document title), url and local_file "
                                "(the document's file). date, pdf_file and group are optional.")
    report.has_group_column = "group" in columns

    parsed = []  # (place, fields, document status, pdf status)
    seen_ids: dict[str, int] = {}
    named: dict[str, set[str]] = {}
    referenced_names: set[str] = set()
    try:
        for row_number, row in enumerate(reader, 2):
            report.csv_rows += 1
            if missing or duplicates:
                continue
            if None in row or any(value is None for value in row.values()):
                collect.block(f"Row {row_number} has a different number of cells from the header row.",
                              next_step=f"Fix row {row_number} in the CSV.")
                continue
            fields = {key: row[header].strip() for key, header in columns.items()}
            firm, title = fields["firm"], fields["source"]
            place = Place(row_number, firm, title)
            if not firm or not title or any("\x00" in value for value in fields.values()):
                collect.block(f"Row {row_number}: the firm or the document title (source) is blank.",
                              next_step=f"Fill them in, in row {row_number} of the CSV.")
                parsed.append((place, fields, "—", "—"))
                continue
            source_id = ingest.slugify(f"{firm} {title}")
            if source_id in seen_ids:
                collect.block(f"Row {row_number} has the same firm and title as row {seen_ids[source_id]}.",
                              next_step="Give each document its own title.")
            else:
                seen_ids[source_id] = row_number

            document_status = "Missing"
            local_raw = fields.get("local_file", "")
            local_pdf = False
            if not local_raw:
                collect.block(f"Row {row_number}: no file is named in the document column (local_file).",
                              next_step=f"Add the document's file name to row {row_number} of the CSV.")
            else:
                relative, found = _check_file(collect, intake, local_raw, row_number, column="local_file",
                                              suffixes=DOCUMENT_SUFFIXES, renders=renders)
                if found and relative in rendered_pdfs:
                    document_status, local_pdf = "PDF from HTML", True
                elif found:
                    local_pdf = _kind(relative) == "pdf"
                    document_status = "PDF" if local_pdf else "Markdown"
                if relative:
                    named.setdefault(PurePosixPath(relative).name, set()).add(relative)
                    referenced_names.add(PurePosixPath(rendered_pdfs.get(relative, relative)).name)

            pdf_raw = fields.get("pdf_file", "")
            if pdf_raw and local_pdf:
                collect.block(f"Row {row_number}: this document is already a PDF, so leave its PDF column "
                              "(pdf_file) empty.", next_step=f"Clear pdf_file in row {row_number} of the CSV.")
                pdf_status = "—"
            elif pdf_raw:
                relative, found = _check_file(collect, intake, pdf_raw, row_number, column="pdf_file",
                                              suffixes=PDF_SUFFIXES | HTML_SUFFIXES, renders=renders)
                pdf_status = ("From HTML" if relative in rendered_pdfs else "Found") if found else "Missing"
                if relative:
                    named.setdefault(PurePosixPath(relative).name, set()).add(relative)
                    referenced_names.add(PurePosixPath(rendered_pdfs.get(relative, relative)).name)
            else:
                pdf_status = "—"
                if not local_pdf:
                    collect.warn("no_pdf", NO_PDF, place)

            try:
                ingest.resolve_url(fields["url"])
            except ValueError:
                collect.block(f"Row {row_number}: the web address (url) isn't valid:", code=fields["url"],
                              next_step=f"Fix it, or leave it empty, in row {row_number} of the CSV.")
            if not fields.get("date"):
                collect.warn("no_date", NO_DATE, place)
            parsed.append((place, fields, document_status, pdf_status))
    except csv.Error:
        collect.block(f"The CSV can't be read after row {report.csv_rows + 1}.",
                      next_step="Check for a stray quote mark in that row and upload the CSV again.")

    for name, paths in sorted(named.items()):
        if len(paths) > 1:
            collect.block("Two rows name different files with the same name:", code=name,
                          next_step=f"Named as {', '.join(sorted(paths))}. Files are matched by name, so rename one "
                                    "file and its entry in the CSV.")

    if report.csv_rows == 0 and not missing and not duplicates:
        collect.block("The CSV lists no documents.", next_step="Add one row for each document.")

    # Document groups from the group column.
    members = Counter(fields.get("group", "") for _, fields, _, _ in parsed if fields.get("group"))
    position: dict[str, int] = {}
    rows = []
    for place, fields, document_status, pdf_status in parsed:
        label = fields.get("group", "")
        group_text = "—"
        if label and members[label] > 1:
            position[label] = position.get(label, 0) + 1
            group_text = f"{position[label]} of {members[label]}"
        rows.append(SourceRow(place.row, place.firm, fields.get("date", ""), place.title,
                              document_status, pdf_status, group_text))
    report.rows = rows
    report.documents = len(parsed)
    report.rendered = sum(1 for row in rows if row.document == "PDF from HTML" or row.pdf == "From HTML")
    report.companion_groups = sum(1 for count in members.values() if count > 1)
    report.grouped_documents = sum(count for count in members.values() if count > 1)
    if parsed:
        report.units = len(parsed) - sum(members.values()) + len(members)
        report.standalone = report.units - report.companion_groups

    unreferenced = [name for name in held if name not in referenced_names]
    if unreferenced:
        issue = Issue("warning", "These uploaded files aren't named in the CSV and won't be used:", unreferenced[0],
                      names=unreferenced[1:])
        collect.grouped["unreferenced"] = issue

    if not collect.blocking:
        try:
            manifest = freeze_manifest(csv_path)
            units = build_units(manifest)
        except BatchError as exc:
            collect.block("The CSV or one of its files can't be used: " + _strip_root(str(exc), intake),
                          next_step="Fix the CSV or the file and upload it again.")
        else:
            report.manifest = manifest
            report.documents = len(manifest.sources)
            report.units = len(units)
            groups = [unit for unit in units if len(unit.source_ids) > 1]
            report.companion_groups = len(groups)
            report.grouped_documents = sum(len(unit.source_ids) for unit in groups)
            report.standalone = report.units - report.companion_groups

    report.blocking = collect.blocking
    order = ("no_pdf", "no_date", "unreferenced")
    report.warnings = [collect.grouped[key] for key in order if key in collect.grouped]
    return report



__all__ = [
    "Issue", "Place", "Report", "SourceRow", "build_report", "expand_uploads", "file_name", "held_files",
    "place_uploads", "prepare", "render_html", "render_records", "report_for", "store_files",
]