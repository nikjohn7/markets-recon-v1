"""Client export from authoritative results, with saved-CSV compatibility.

This deterministic projection keeps the client-facing format:

- the four structured commentary columns replace `Full Commentary` (parsed
  from the blob for legacy rows, taken directly from new rows);
- `Basis` and `Checker doubt` come from authoritative results;
- saved CSVs and intermediate diagnostics retain the historical client format;
- `char:` locators (HTML / transcript chunk offsets) are blank, keeping any
  figure name that followed them;
- reconciliation decisions, unresolved rows and review flags are preserved;
- the files are written as BOM-prefixed UTF-8 with single-line cells, plus a
  native .xlsx twin (see src/csvio.py).

Usage:
    python -m marketsrecon.export --results <results.json> --out-dir <dir>
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from marketsrecon import results
from marketsrecon.commentary import commentary_from_row, row_columns
from marketsrecon.csvio import clean_cell, read_csv, write_csv_and_xlsx

_SAVED_CLIENT_COLUMNS = (
    "Firm",
    "Date",
    "Source",
    "URL",
    "Sub-Asset Class",
    "Asset Class Category",
    "Canva Groupings",
    "Asset Class",
    "View",
    "Reasoning",
    "Verbatim Evidence",
    "Locator",
    "Reviewer Notes",
    "confidence",
    "band",
    "review_flag",
)

CLIENT_COLUMNS = (*_SAVED_CLIENT_COLUMNS, "Basis", "Checker doubt")

_BASIS_LABELS = {"stated": "Stated", "inferred": "Inferred", "forecast_delta": "Forecast"}
_CHECKER_DOUBT_LABELS = (
    ("supports_view", "Direction"),
    ("forward_looking", "Stance"),
    ("asset_match", "Asset scope"),
)

CLIENT_FAILURE_COLUMNS = (
    "Firm",
    "Source",
    "Sub-Asset Class",
    "View (proposed)",
    "What happened",
    "Explanation",
    "Evidence / notes",
)

def normalize_row(row: dict[str, str]) -> dict[str, str]:
    """A copy of the row with the structured columns present and current
    (rendered from the row's commentary) and reader-facing locators."""
    out = dict(row)
    commentary = commentary_from_row(row)
    out.update(row_columns(commentary))
    return out


def _label_rank() -> dict[str, int]:
    from marketsrecon.assemble import CLIENT_FAILURE_LABELS

    ranks: dict[str, int] = {}
    for rank, (label, _) in enumerate(CLIENT_FAILURE_LABELS.values()):
        ranks.setdefault(label, rank)
    return ranks


def _failure_key(row: dict[str, str]) -> tuple[tuple[str, str], ...]:
    # Compared as written to disk (single-line cells), so a row read back from
    # a failures file matches the same row built in memory.
    return tuple(sorted((k, clean_cell(v or "")) for k, v in row.items()))


def merge_failure_rows(existing: list[dict[str, str]], added: list[dict[str, str]]) -> list[dict[str, str]]:
    """Append new client failure rows in label-block order (stable within a
    label), matching the pipeline's importance sort. Exact repeats are listed
    once: the same candidate proposed in several chunks reads identically in
    the client columns, and re-exporting a run whose failures file already
    holds its shared-key losers must not list them twice."""
    ranks = _label_rank()
    seen: set[tuple[tuple[str, str], ...]] = set()
    rows: list[dict[str, str]] = []
    for row in [*existing, *added]:
        key = _failure_key(row)
        if key not in seen:
            seen.add(key)
            rows.append(row)
    return sorted(rows, key=lambda r: ranks.get(r.get("What happened", ""), -1))


def _project_client_rows(rows: list[dict[str, str]], columns: tuple[str, ...]) -> tuple[list[dict[str, str]], dict[str, int]]:
    projected = [{column: row.get(column, "") for column in columns} for row in rows]
    stats = {
        "rows_in": len(rows),
        "rows_out": len(projected),
        "review_rows": sum(row["review_flag"] in {"review", "strong_review"} for row in projected),
        "blank_locators": sum(not row["Locator"] for row in projected),
        "merged_rows": sum("||||" in row["Verbatim Evidence"] for row in projected),
    }
    return projected, stats


def client_rows(rows: list[dict[str, str]]) -> tuple[list[dict[str, str]], list[dict[str, str]], dict[str, int]]:
    """Project saved rows and source-stage diagnostics."""
    projected, stats = _project_client_rows([normalize_row(row) for row in rows], _SAVED_CLIENT_COLUMNS)
    return projected, [], stats


def client_rows_from_results(data: results.ResultsFile) -> tuple[list[dict[str, str]], dict[str, int]]:
    """Project the client columns from validated results and their supporting passages."""
    from marketsrecon.result_projection import output_rows

    rows = output_rows(data)
    problems = results.firm_leaf_problems((row["Firm"], row["Sub-Asset Class"]) for row in rows)
    if problems:
        raise results.ResultsValidationError(problems)
    checkers = {passage.passage_id: passage.checker for passage in data.passages}
    for row, result in zip(rows, results.results_by_call(data), strict=True):
        supporting_checkers = [checkers[pid] for pid in result.passage_ids]
        doubts = [label for field, label in _CHECKER_DOUBT_LABELS
                  if (field != "forward_looking" or result.view != "UNCERTAIN")
                  and any(getattr(checker, field) == "unclear" for checker in supporting_checkers)]
        if not doubts and any(checker.status == "missing" for checker in supporting_checkers):
            doubts.append("Not checked")
        row["Basis"] = _BASIS_LABELS[result.basis]
        row["Checker doubt"] = "; ".join(doubts)
    return _project_client_rows(rows, CLIENT_COLUMNS)


def _write_client_files(out: Path, rows, stats, failures, stem: str, columns: tuple[str, ...]) -> dict[str, object]:
    csv_path, xlsx_path = write_csv_and_xlsx(out / f"{stem}.csv", columns, rows)
    report = {**stats, "output_csv": str(csv_path), "output_xlsx": str(xlsx_path)}
    if failures is not None:
        f_csv, f_xlsx = write_csv_and_xlsx(out / "failures-client.csv", CLIENT_FAILURE_COLUMNS, failures)
        report.update(failure_rows=len(failures), failures_csv=str(f_csv), failures_xlsx=str(f_xlsx))
    return report


def write_client_files(
    out_dir: str | Path,
    output_rows: list[dict[str, str]],
    failure_rows: list[dict[str, str]] | None = None,
    *,
    stem: str = "output-client",
) -> dict[str, object]:
    """Write the client twin of intermediate diagnostic rows or saved CSVs."""
    projected, _, stats = client_rows(output_rows)
    failures = merge_failure_rows(failure_rows, []) if failure_rows is not None else None
    return _write_client_files(Path(out_dir), projected, stats, failures, stem, _SAVED_CLIENT_COLUMNS)


def _write_report(out_dir: Path, report: dict[str, object], inputs: list[Path], captured: dict) -> None:
    from marketsrecon import provenance

    lines = provenance.stage_lines("export", inputs, captured=captured)
    (out_dir / "export-report.md").write_text(render_report(report) + "\n" + "\n".join(lines), encoding="utf-8")


def export(
    results_path: str | Path, out_dir: str | Path, *, stem: str = "output-client",
    published_dir: str | Path | None = None,
) -> dict[str, object]:
    """Write client CSV/XLSX and failures from a validated results file."""
    from marketsrecon import provenance, result_projection

    path, out = Path(results_path), Path(out_dir)
    captured = provenance.capture_stage([path])
    data = results.load_results(path.read_text(encoding="utf-8"))
    rows, stats = client_rows_from_results(data)
    failures, _ = result_projection.failure_client_rows(data)
    report = _write_client_files(out, rows, stats, failures, stem, CLIENT_COLUMNS)
    report_paths = report
    if published_dir is not None:
        report_paths = {
            key: str(Path(published_dir) / Path(value).name)
            if key in {"output_csv", "output_xlsx", "failures_csv", "failures_xlsx"} else value
            for key, value in report.items()
        }
    _write_report(out, report_paths, [path], captured)
    return report


def export_saved_csv(
    output_csv: str | Path,
    out_dir: str | Path,
    *,
    failures_csv: str | Path | None = None,
    failures_spreadsheet_escaped: bool = False,
) -> dict[str, object]:
    """Re-export saved CSVs for historical comparisons with no result contract."""
    from marketsrecon import provenance

    inputs = [Path(output_csv)]
    if failures_csv is not None:
        inputs.append(Path(failures_csv))
    captured = provenance.capture_stage(inputs)
    _, rows = read_csv(output_csv)
    failures = read_csv(failures_csv, spreadsheet_escaped=failures_spreadsheet_escaped)[1] if failures_csv is not None else None
    report = write_client_files(out_dir, rows, failures)
    _write_report(Path(out_dir), report, inputs, captured)
    return report


def render_report(report: dict[str, object]) -> str:
    lines = ["# Client export report", ""]
    for key, value in report.items():
        lines.append(f"- {key}: {value}")
    lines.append("")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m marketsrecon.export",
        description="Write the client-facing CSV and XLSX from authoritative results.",
    )
    parser.add_argument("--results", required=True, type=Path, help="validated reconciled results.json")
    parser.add_argument("--out-dir", required=True, type=Path)
    parser.add_argument("--stem", default="output-client", help="file stem for the client output (default output-client)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    report = export(args.results, args.out_dir, stem=args.stem)
    print(render_report(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
