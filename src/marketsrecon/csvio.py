"""The one CSV writer every deliverable goes through.

The writer applies the same rules to each CSV so spreadsheet readers can
preserve the text and row boundaries.

- **Encoding.** A UTF-8 byte-order mark helps Excel detect the encoding and
  display characters such as curly quotes. The CSV reader accepts UTF-8
  with or without the mark.
- **Embedded newlines.** The writer flattens each cell to one line so
  spreadsheet imports keep each record on one row.
- **Em dashes.** The writer replaces them with hyphens to apply the output
  style consistently.

`write_xlsx` writes the same rows as a native Excel workbook.
"""

from __future__ import annotations

import csv
import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

CSV_ENCODING = "utf-8-sig"

_LINE_BREAKS = re.compile(r"[\r\n  ]+")
_RUN_OF_SPACES = re.compile(r"[ \t]{2,}")
# Apply the output style even when model text contains an em dash.
_EM_DASH = "—"


def clean_cell(value: object) -> str:
    """One line, no control characters, no em dashes, as a string. None
    becomes ""."""
    if value is None:
        return ""
    text = _LINE_BREAKS.sub(" ", str(value)).replace(_EM_DASH, "-")
    return _RUN_OF_SPACES.sub(" ", text).strip()


def clean_row(row: Mapping[str, object]) -> dict[str, str]:
    return {key: clean_cell(value) for key, value in row.items()}


def spreadsheet_cell(value: object) -> str:
    """Escape formula-like text in a CSV intended for spreadsheet users."""
    text = clean_cell(value)
    return "'" + text if text.startswith(("=", "+", "-", "@", "'")) else text


def write_csv(
    path: str | Path,
    columns: Sequence[str],
    rows: Iterable[Mapping[str, object]],
    *, spreadsheet_safe: bool = True,
) -> Path:
    """Write BOM-prefixed CSV, escaping spreadsheet formulas by default.

    Set spreadsheet_safe=False only for machine-interchange files whose exact
    text must be read back. Such files must not be opened in a spreadsheet.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", newline="", encoding=CSV_ENCODING) as handle:
        writer = csv.DictWriter(handle, fieldnames=list(columns), extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: spreadsheet_cell(value) for key, value in row.items()} if spreadsheet_safe else clean_row(row))
    return target


def read_csv(path: str | Path, *, spreadsheet_escaped: bool = False) -> tuple[list[str], list[dict[str, str]]]:
    """Read a CSV written by this module (or any UTF-8 CSV, BOM or not).
    Returns (column names, rows)."""
    with Path(path).open(newline="", encoding=CSV_ENCODING) as handle:
        reader = csv.DictReader(handle)
        rows = [dict(row) for row in reader]
        if spreadsheet_escaped:
            for row in rows:
                for key, value in row.items():
                    if isinstance(value, str) and len(value) > 1 and value[0] == "'" and value[1] in "=+-@'":
                        row[key] = value[1:]
        return list(reader.fieldnames or []), rows


def write_xlsx(
    path: str | Path,
    columns: Sequence[str],
    rows: Iterable[Mapping[str, object]],
    *,
    sheet_title: str = "Sheet1",
) -> Path:
    """Write the same rows as a native .xlsx (one sheet, header row bold,
    header frozen, auto-filter on). Cells are flattened exactly as in the CSV
    so the two files are interchangeable."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font
    from openpyxl.utils import get_column_letter

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = sheet_title[:31]
    names = list(columns)
    sheet.append(names)
    for cell in sheet[1]:
        cell.font = Font(bold=True)
        cell.alignment = Alignment(vertical="top")
    row_count = 0
    for row in rows:
        cleaned = clean_row(row)
        sheet.append([cleaned.get(name, "") for name in names])
        for cell in sheet[sheet.max_row]:
            if cell.data_type == "f":
                cell.data_type = "s"
        row_count += 1
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = f"A1:{get_column_letter(len(names))}{row_count + 1}"
    for index, name in enumerate(names, start=1):
        # Readable default widths: long text columns wide, everything else narrow.
        wide = name.lower() in {
            "full commentary", "reasoning", "verbatim evidence", "reviewer notes",
            "evidence / notes", "explanation", "source", "url",
        }
        sheet.column_dimensions[get_column_letter(index)].width = 60 if wide else 18
    workbook.save(target)
    return target


def write_csv_and_xlsx(
    path: str | Path,
    columns: Sequence[str],
    rows: Sequence[Mapping[str, object]],
) -> tuple[Path, Path]:
    """Write `<path>` as CSV and `<path with .xlsx>` as a workbook."""
    csv_path = write_csv(path, columns, rows, spreadsheet_safe=True)
    xlsx_path = write_xlsx(csv_path.with_suffix(".xlsx"), columns, rows)
    return csv_path, xlsx_path
