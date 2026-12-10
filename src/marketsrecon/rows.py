"""Output row loading shared by summary consumers (extracted from crosscheck)."""
from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path

from marketsrecon.normalize import leaf_key, normalize_firm

class RowLoadError(RuntimeError):
    """A fatal problem loading an output CSV."""

@dataclass(frozen=True, slots=True)
class Row:
    """One output.csv row, tagged with the file it came from."""

    source_file: str
    firm: str
    firm_key: str
    leaf: str
    view: str
    date: str
    source_title: str
    confidence: str
    band: str
    commentary: str
    index: int  # 0-based data-row index within its source file


_REQUIRED_COLUMNS = frozenset({"Firm", "Sub-Asset Class", "View"})


def load_rows(paths: list[Path]) -> list[Row]:
    """Load every row from every output.csv, tagging each with its source file.

    Firm and leaf are folded through the imported `marketsrecon.normalize` normalization so the
    join key is identical to all consumers'."""
    rows: list[Row] = []
    for path in paths:
        rows.extend(_read_rows(path))
    return rows


def _read_rows(path: Path) -> list[Row]:
    if not path.is_file():
        raise RowLoadError(f"output not found: {path}")
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            raise RowLoadError(f"CSV is empty: {path}")
        missing = _REQUIRED_COLUMNS - set(reader.fieldnames)
        if missing:
            raise RowLoadError(
                f"{path} missing required columns: {', '.join(sorted(missing))}"
            )
        tag = str(path)
        rows: list[Row] = []
        for index, raw in enumerate(reader):
            firm = (raw.get("Firm") or "").strip()
            rows.append(
                Row(
                    source_file=tag,
                    firm=firm,
                    firm_key=normalize_firm(firm),
                    leaf=leaf_key(raw.get("Sub-Asset Class") or ""),
                    view=(raw.get("View") or "").strip(),
                    date=(raw.get("Date") or "").strip(),
                    source_title=(raw.get("Source") or "").strip(),
                    confidence=(raw.get("confidence") or "").strip(),
                    band=(raw.get("band") or "").strip(),
                    commentary=(raw.get("Full Commentary") or "").strip(),
                    index=index,
                )
            )
        return rows
