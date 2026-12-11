"""Upload placement and the validation report shown before a plan is built.

The engine's `batch_plan.freeze_manifest` stops at the first bad row. This
module reads every row with the same column aliases and rules and lists every
blocking issue and warning, so the operator can fix them all at once. When no
row has a blocking issue, `freeze_manifest` itself runs as the authoritative
check, and its refusal is reported as a blocking issue.

Uploads: browsers send file names without folders. The source CSV is stored
at `intake/sources.csv`. Every other file is kept in `intake/uploads/` by its
file name and copied to the relative path the CSV names for it (`local_file`,
`pdf_file`), so the CSV's paths resolve. Placement runs again after every
upload, so files uploaded before the CSV are matched once it arrives.
"""
from __future__ import annotations

import csv
import io
import threading
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from marketsrecon import ingest
from marketsrecon.batch_plan import BatchError, FrozenManifest, build_units, freeze_manifest

from marketsrecon.app.storage import DataDir, SOURCE_CSV

UPLOADS = "uploads"
PDF_SUFFIXES = frozenset({".pdf"})
REQUIRED_COLUMNS = ("firm", "source", "url", "local_file")
OPTIONAL_COLUMNS = ("date", "pdf_file", "group")
NO_DATE = "No date. If this document disagrees with another from the same firm, recency cannot decide between them."
BACKSLASH = chr(92)
NO_PDF = "No PDF listed. Pages cannot be checked against a PDF."


# --------------------------------------------------------------------------- #
# Report structures
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Place:
    """Where an issue occurs: a CSV row (header is row 1), its firm and title."""

    row: int
    firm: str = ""
    title: str = ""

    @property
    def text(self) -> str:
        parts = [f"row {self.row}"]
        if self.firm:
            parts.append(self.firm)
        if self.title:
            parts.append(self.title)
        return ", ".join(parts)


@dataclass
class Issue:
    """One blocking issue or warning. `code` holds a file path or name shown in monospace."""

    level: str  # "blocking" or "warning"
    message: str
    code: str | None = None
    next_step: str | None = None
    places: list[Place] = field(default_factory=list)
    # Extra names shown in monospace after the first (unreferenced uploads).
    names: list[str] = field(default_factory=list)

    @property
    def prefix(self) -> str:
        return "Blocking:" if self.level == "blocking" else "Warning:"


@dataclass(frozen=True)
class SourceRow:
    """One row of the source CSV as the table shows it."""

    row: int
    firm: str
    date: str
    title: str
    markdown: str  # "Found", "Missing" or "—"
    pdf: str
    group: str  # "1 of 2" or "—"


@dataclass
class Report:
    """The validation report for a draft batch."""

    csv_present: bool = False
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
    uploaded_other: int = 0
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
# Paths named in the CSV
# --------------------------------------------------------------------------- #


def safe_relative(raw: str) -> tuple[str | None, str | None]:
    """(normalized relative POSIX path, None) or (None, reason) for a CSV file path."""
    text = raw.strip()
    if not text:
        return None, "empty"
    if "\x00" in text:
        return None, "The path contains a NUL character."
    if BACKSLASH in text:
        return None, "Use forward slashes in the path."
    if text.startswith(("/", "~")) or (len(text) > 1 and text[0].isalpha() and text[1] == ":"):
        return None, "Use a path relative to the source CSV, not an absolute path."
    path = PurePosixPath(text)
    if any(part == ".." for part in path.parts):
        return None, "Use a path inside the source CSV's folder, without '..'."
    if not path.parts or any(part.startswith(".") for part in path.parts):
        return None, "Hidden files and folders cannot be uploaded."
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
# Upload placement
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
    """Copy each held upload to every path the CSV names with the same file name."""
    csv_path = data.source_csv(bid)
    if not csv_path.is_file():
        return
    held = set(held_files(data, bid))
    folder = holding_dir(data, bid)
    with _PLACE_LOCK:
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
    """Store uploaded (file name, file object) pairs; returns the stored names.

    One `.csv` becomes `intake/sources.csv`; every other file goes to the holding
    area. Placement runs once afterwards.
    """
    stored = []
    for name, handle in files:
        if PurePosixPath(name).suffix.lower() == ".csv":
            data.store_upload(bid, SOURCE_CSV, handle)
        else:
            data.store_upload(bid, f"{UPLOADS}/{name}", handle)
        stored.append(name)
    place_uploads(data, bid)
    return stored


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

    def block(self, message: str, place: Place | None = None, *, code: str | None = None,
              next_step: str | None = None) -> None:
        self.blocking.append(Issue("blocking", message, code, next_step, [place] if place else []))

    def warn(self, key: str, message: str, place: Place | None = None) -> None:
        issue = self.grouped.setdefault(key, Issue("warning", message))
        if place:
            issue.places.append(place)


def _check_file(
    collect: _Collector, intake: Path, raw: str, place: Place, *, column: str, suffixes: frozenset[str], kind: str,
) -> tuple[str | None, bool]:
    """Check one named file; returns (relative path or None, found)."""
    relative, reason = safe_relative(raw)
    if relative is None:
        collect.block(f"File path not allowed in {column}:", place, code=raw.strip(),
                      next_step=f"{reason} Correct {column} in row {place.row} of the source CSV.")
        return None, False
    if PurePosixPath(relative).suffix.lower() not in suffixes:
        allowed = " or ".join(sorted(suffixes))
        collect.block(f"Unsupported file type in {column} (use {allowed}):", place, code=relative,
                      next_step=f"Correct {column} in row {place.row} of the source CSV.")
        return relative, False
    if not _file_present(intake, relative):
        if kind == "pdf":
            collect.block("PDF listed but not uploaded:", place, code=relative,
                          next_step=f"Upload this PDF, or clear pdf_file in row {place.row} of the source CSV.")
        else:
            collect.block("Markdown file not found:", place, code=relative,
                          next_step=f"Upload this Markdown file, or correct local_file in row {place.row} "
                                    "of the source CSV.")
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
    """The validation report, reused while the batch's intake files are unchanged."""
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
    """Read every row of the batch's source CSV and list every issue."""
    report = Report()
    intake = data.intake_dir(bid)
    held = held_files(data, bid)
    for name in held:
        suffix = PurePosixPath(name).suffix.lower()
        if suffix in ingest.MARKDOWN_SUFFIXES:
            report.uploaded_markdown += 1
        elif suffix == ".pdf":
            report.uploaded_pdfs += 1
        else:
            report.uploaded_other += 1

    collect = _Collector()
    csv_path = data.source_csv(bid)
    if not csv_path.is_file():
        collect.block("No source CSV uploaded.", next_step="Upload the source CSV.")
        report.blocking = collect.blocking
        return report
    report.csv_present = True

    try:
        text = _decode(csv_path.read_bytes())
    except (OSError, UnicodeError) as exc:
        collect.block(f"The source CSV cannot be read as UTF-8 text: {exc}",
                      next_step="Save the source CSV as UTF-8 and upload it again.")
        report.blocking = collect.blocking
        return report

    reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
    try:
        fieldnames = reader.fieldnames
    except csv.Error as exc:
        collect.block(f"The source CSV cannot be read: {exc}", next_step="Fix the source CSV and upload it again.")
        report.blocking = collect.blocking
        return report
    columns, duplicates = _columns(fieldnames)
    for key in duplicates:
        collect.block(f"The source CSV has more than one column for {key}.", code=key,
                      next_step="Keep one column for each field.")
    missing = [key for key in REQUIRED_COLUMNS if key not in columns]
    if missing:
        collect.block(f"The source CSV is missing required columns: {', '.join(missing)}.",
                      next_step="Required columns: firm, source, url, local_file. "
                                "Optional: date, pdf_file, group.")
    report.has_group_column = "group" in columns

    parsed = []  # (place, fields, markdown status, pdf status)
    seen_ids: dict[str, int] = {}
    named: dict[str, set[str]] = {}
    referenced_names: set[str] = set()
    try:
        for row_number, row in enumerate(reader, 2):
            report.csv_rows += 1
            if missing or duplicates:
                continue
            if None in row or any(value is None for value in row.values()):
                collect.block("Row does not match the header (wrong number of fields).", Place(row_number),
                              next_step=f"Fix row {row_number} of the source CSV.")
                continue
            fields = {key: row[header].strip() for key, header in columns.items()}
            firm, title = fields["firm"], fields["source"]
            place = Place(row_number, firm, title)
            if not firm or not title or any("\x00" in value for value in fields.values()):
                collect.block("Missing firm or source title.", place,
                              next_step=f"Fill in firm and source in row {row_number} of the source CSV.")
                parsed.append((place, fields, "—", "—"))
                continue
            source_id = ingest.slugify(f"{firm} {title}")
            if source_id in seen_ids:
                collect.block(f"Duplicate source: same firm and title as row {seen_ids[source_id]}.", place,
                              next_step="Give each document a distinct firm and title.")
            else:
                seen_ids[source_id] = row_number

            markdown_status = "Missing"
            local_raw = fields.get("local_file", "")
            if not local_raw:
                collect.block("No Markdown file listed in local_file.", place,
                              next_step=f"Fill in local_file in row {row_number} of the source CSV.")
            else:
                relative, found = _check_file(collect, intake, local_raw, place, column="local_file",
                                              suffixes=ingest.MARKDOWN_SUFFIXES, kind="markdown")
                markdown_status = "Found" if found else "Missing"
                if relative:
                    named.setdefault(PurePosixPath(relative).name, set()).add(relative)
                    referenced_names.add(PurePosixPath(relative).name)

            pdf_raw = fields.get("pdf_file", "")
            if pdf_raw:
                relative, found = _check_file(collect, intake, pdf_raw, place, column="pdf_file",
                                              suffixes=PDF_SUFFIXES, kind="pdf")
                pdf_status = "Found" if found else "Missing"
                if relative:
                    named.setdefault(PurePosixPath(relative).name, set()).add(relative)
                    referenced_names.add(PurePosixPath(relative).name)
            else:
                pdf_status = "—"
                collect.warn("no_pdf", NO_PDF, place)

            try:
                ingest.resolve_url(fields["url"])
            except ValueError as exc:
                collect.block(f"Invalid URL: {exc}", place, code=fields["url"],
                              next_step=f"Correct url in row {row_number} of the source CSV.")
            if not fields.get("date"):
                collect.warn("no_date", NO_DATE, place)
            parsed.append((place, fields, markdown_status, pdf_status))
    except csv.Error as exc:
        collect.block(f"The source CSV cannot be read after row {report.csv_rows + 1}: {exc}",
                      next_step="Fix the source CSV and upload it again.")

    for name, paths in sorted(named.items()):
        if len(paths) > 1:
            collect.block("Rows name different files with the same file name:", code=name,
                          next_step=f"Named as {', '.join(sorted(paths))}. Uploads are matched by file name; "
                                    "rename one of the files and its CSV entry.")

    if report.csv_rows == 0 and not missing and not duplicates:
        collect.block("The source CSV has no sources.", next_step="Add one row for each document.")

    # Companion groups from the group column.
    members = Counter(fields.get("group", "") for _, fields, _, _ in parsed if fields.get("group"))
    position: dict[str, int] = {}
    rows = []
    for place, fields, markdown_status, pdf_status in parsed:
        label = fields.get("group", "")
        group_text = "—"
        if label and members[label] > 1:
            position[label] = position.get(label, 0) + 1
            group_text = f"{position[label]} of {members[label]}"
        rows.append(SourceRow(place.row, place.firm, fields.get("date", ""), place.title,
                              markdown_status, pdf_status, group_text))
    report.rows = rows
    report.documents = len(parsed)
    report.companion_groups = sum(1 for count in members.values() if count > 1)
    report.grouped_documents = sum(count for count in members.values() if count > 1)
    if parsed:
        report.units = len(parsed) - sum(members.values()) + len(members)
        report.standalone = report.units - report.companion_groups

    unreferenced = [name for name in held if name not in referenced_names]
    if unreferenced:
        issue = Issue("warning", "Uploaded but not named in the source CSV:", unreferenced[0],
                      names=unreferenced[1:])
        collect.grouped["unreferenced"] = issue

    if not collect.blocking:
        try:
            manifest = freeze_manifest(csv_path)
            units = build_units(manifest)
        except BatchError as exc:
            collect.block(_strip_root(str(exc), intake), next_step="Fix the source CSV or its files.")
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
