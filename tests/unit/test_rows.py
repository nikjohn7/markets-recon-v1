import csv
import tempfile
import unittest
from pathlib import Path
from marketsrecon.rows import Row, load_rows, RowLoadError

_COLUMNS = (
    "Firm",
    "Date",
    "Source",
    "URL",
    "Sub-Asset Class",
    "Asset Class Category",
    "Canva Groupings",
    "Asset Class",
    "View",
    "Full Commentary",
    "confidence",
    "band",
    "review_flag",
    "basis",
    "checker_strength",
    "call_language",
)


def _write_output(path: Path, rows: list[dict[str, str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def _row(firm: str, leaf: str, view: str, **extra: str) -> dict[str, str]:
    base = {
        "Firm": firm,
        "Date": extra.get("Date", "1/1/2026"),
        "Source": extra.get("Source", f"{firm} Outlook"),
        "URL": extra.get("URL", "http://example.com"),
        "Sub-Asset Class": leaf,
        "View": view,
        "Full Commentary": extra.get("Full Commentary", f"{firm} view on {leaf}."),
        "confidence": extra.get("confidence", "80"),
        "band": extra.get("band", "High"),
    }
    return base


class LoadingTests(unittest.TestCase):
    def test_multi_file_loading_tags_each_row_with_source_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            a = Path(tmp) / "a.csv"
            b = Path(tmp) / "b.csv"
            _write_output(a, [_row("Aberdeen", "US Equities", "O")])
            _write_output(b, [_row("Aberdeen", "US Equities", "O")])

            rows = load_rows([a, b])

            self.assertEqual(2, len(rows))
            self.assertEqual({str(a), str(b)}, {r.source_file for r in rows})
            self.assertEqual({0}, {r.index for r in rows})

    def test_missing_required_column_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.csv"
            with path.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fieldnames=["Firm", "View"])
                writer.writeheader()
            with self.assertRaises(RowLoadError):
                load_rows([path])



class RowNormalizationTests(unittest.TestCase):
    def test_loaded_rows_fold_firm_variants_and_strip_leaf_whitespace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            a = Path(tmp) / "a.csv"
            b = Path(tmp) / "b.csv"
            _write_output(a, [_row("J.P. Morgan", "  US Equities  ", "O")])
            _write_output(b, [_row("JP Morgan", "US Equities", "O")])
            rows = load_rows([a, b])
        self.assertTrue(all(isinstance(row, Row) for row in rows))
        self.assertEqual(rows[0].firm_key, rows[1].firm_key)
        self.assertEqual("US Equities", rows[0].leaf)
        self.assertEqual(rows[0].leaf, rows[1].leaf)
