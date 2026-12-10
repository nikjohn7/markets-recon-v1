from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from marketsrecon.csvio import read_csv, write_csv
from marketsrecon.export import (
    CLIENT_COLUMNS,
    client_rows,
    export,
    export_saved_csv,
    merge_failure_rows,
    normalize_row,
)


def _legacy_row(**extra) -> dict[str, str]:
    base = {
        "Firm": "Wellington Management", "Date": "29/06/2026", "Source": "Equity Market Outlook",
        "URL": "https://x", "Sub-Asset Class": "Asia Equities", "Asset Class Category": "Equities - Region",
        "Canva Groupings": "Equities", "Asset Class": "Equities", "View": "O",
        "Full Commentary": "Wellington favours Asia. Evidence: We favour Asia ex Japan. Locator: char:0-8000. Checker: not run.",
        "confidence": "82", "band": "High", "review_flag": "none", "basis": "stated",
        "checker_strength": "decisive", "call_language": "explicit_stance", "quote_match": "exact",
    }
    base.update(extra)
    return base


class NormalizeTest(unittest.TestCase):
    def test_legacy_row_gains_structured_columns_and_blank_html_locator(self) -> None:
        row = normalize_row(_legacy_row())
        self.assertEqual("Wellington favours Asia.", row["Reasoning"])
        self.assertEqual("We favour Asia ex Japan", row["Verbatim Evidence"])
        self.assertEqual("", row["Locator"])
        self.assertEqual("Checker: not run.", row["Reviewer Notes"])
        # Full Commentary is re-rendered without the char: locator clause.
        self.assertEqual(
            "Wellington favours Asia. Evidence: We favour Asia ex Japan. Checker: not run.",
            row["Full Commentary"],
        )


class ClientRowsTest(unittest.TestCase):
    def test_conflicting_rows_and_review_flags_survive_without_failures(self) -> None:
        rows = [_legacy_row(View="O", review_flag="strong_review"), _legacy_row(View="U", review_flag="review")]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_csv(root / "output.csv", tuple(rows[0]), rows)
            export_saved_csv(root / "output.csv", root / "client")
            result = read_csv(root / "client" / "output-client.csv")[1]
        self.assertEqual([("O", "strong_review"), ("U", "review")], [(r["View"], r["review_flag"]) for r in result])

    def test_reexport_decodes_explicitly_encoded_failures_for_workbook(self) -> None:
        from openpyxl import load_workbook
        from marketsrecon.export import CLIENT_FAILURE_COLUMNS
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_csv(root / "output.csv", tuple(_legacy_row()), [_legacy_row()])
            write_csv(root / "failures.csv", CLIENT_FAILURE_COLUMNS, [{"Evidence / notes": "=example"}, {"Evidence / notes": "'=literal"}])
            export_saved_csv(root / "output.csv", root / "client", failures_csv=root / "failures.csv", failures_spreadsheet_escaped=True)
            sheet = load_workbook(root / "client" / "failures-client.xlsx").active
            self.assertEqual("=example", sheet.cell(2, 7).value)
            self.assertEqual("s", sheet.cell(2, 7).data_type)
            self.assertEqual("'=literal", sheet.cell(3, 7).value)

    def test_projection_drops_diagnostics_and_blob(self) -> None:
        row = _legacy_row(**{"Basis": "Stated", "Checker doubt": "Direction"})
        projected, failures, stats = client_rows([row])
        self.assertEqual(list(CLIENT_COLUMNS[:-2]), list(projected[0]))
        for column in ("Full Commentary", "basis", "checker_strength", "call_language", "quote_match"):
            self.assertNotIn(column, projected[0])
        self.assertEqual((1, 1, 1), (stats["rows_in"], stats["rows_out"], stats["blank_locators"]))
        self.assertEqual([], failures)
        self.assertEqual("none", projected[0]["review_flag"])

    def test_merge_failure_rows_keeps_label_block_order(self) -> None:
        existing = [{"What happened": "Duplicate - already covered"}, {"What happened": "Document could not be ingested"}]
        added = [{"What happened": "Superseded - a newer document from this firm updated this view"}]
        merged = merge_failure_rows(existing, added)
        self.assertEqual(
            ["Document could not be ingested", "Superseded - a newer document from this firm updated this view", "Duplicate - already covered"],
            [r["What happened"] for r in merged],
        )

    def test_merge_failure_rows_lists_exact_repeats_once(self) -> None:
        loser = {"What happened": "Superseded - a newer document from this firm updated this view", "Evidence / notes": "a  b"}
        existing = [{"What happened": "Superseded - a newer document from this firm updated this view", "Evidence / notes": "a b"}]
        self.assertEqual(1, len(merge_failure_rows(existing, [loser])))
        self.assertEqual(1, len(merge_failure_rows([*existing, *existing], [])))

    def test_export_preserves_rows_and_failure_records(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            src = Path(temp_dir) / "output.csv"
            write_csv(src, tuple(_legacy_row()), [_legacy_row(), _legacy_row(View="U", Date="30/06/2026", Source="Later")])
            fail = Path(temp_dir) / "failures-client.csv"
            write_csv(fail, ("Firm", "Source", "Sub-Asset Class", "View (proposed)", "What happened", "Explanation", "Evidence / notes"),
                      [{"Firm": "F", "Source": "S", "Sub-Asset Class": "X", "View (proposed)": "O", "What happened": "Duplicate - already covered", "Explanation": "e", "Evidence / notes": "n\nm"}])
            out = Path(temp_dir) / "client"
            report = export_saved_csv(src, out, failures_csv=fail)
            self.assertEqual((2, 2), (report["rows_in"], report["rows_out"]))
            for name in ("output-client.csv", "output-client.xlsx", "failures-client.csv", "failures-client.xlsx", "export-report.md"):
                self.assertTrue((out / name).is_file(), name)
            columns, rows = read_csv(out / "output-client.csv")
            self.assertEqual(list(CLIENT_COLUMNS[:-2]), columns)
            self.assertEqual(["O", "U"], [r["View"] for r in rows])
            self.assertTrue((out / "output-client.csv").read_bytes().startswith(b"\xef\xbb\xbf"))
            _, failure_rows = read_csv(out / "failures-client.csv")
            self.assertEqual(1, len(failure_rows))
            self.assertEqual("n m", failure_rows[0]["Evidence / notes"])


class AuthoritativeExportTest(unittest.TestCase):
    def test_duplicate_firm_leaf_is_rejected_by_validation_and_export(self):
        from marketsrecon import results
        from marketsrecon.export import client_rows_from_results
        from tests.results_support import SyntheticBuilder

        build = SyntheticBuilder()
        for firm, view in (("Example, AM", "O"), ("example am", "U")):
            document = build.document(view, firm)
            call = build.call(document, "US Large Cap", view, "Invented position.")
            build.result(firm, "US Large Cap", view, [call])
        data = build.finish()
        problem = "multiple results for firm 'example am' and leaf 'US Large Cap' (2 rows)"
        self.assertEqual(results.results_problems(data), [problem])
        with self.assertRaises(results.ResultsValidationError):
            client_rows_from_results(data)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "results.json"
            path.write_text(results.dumps(data), encoding="utf-8")
            with self.assertRaises(results.ResultsValidationError) as rejected:
                export(path, root / "client")
            self.assertEqual(rejected.exception.problems, (problem,))
            self.assertFalse((root / "client").exists())

    def test_validated_results_are_the_only_input(self) -> None:
        from marketsrecon import results
        from tests.results_support import synthetic_results

        data = synthetic_results()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "results.json"
            path.write_text(results.dumps(data), encoding="utf-8")
            report = export(path, root / "client")
            _, rows = read_csv(report["output_csv"], spreadsheet_escaped=True)
            self.assertEqual(
                [(r.sub_asset_class, r.view, r.review_status) for r in results.results_by_call(data)],
                [(row["Sub-Asset Class"], row["View"], row["review_flag"]) for row in rows],
            )
            self.assertTrue(Path(report["failures_xlsx"]).is_file())

    def test_client_columns_use_result_basis_and_all_supporting_checkers(self) -> None:
        from openpyxl import load_workbook

        from marketsrecon import results
        from tests.results_support import SyntheticBuilder

        build = SyntheticBuilder()
        firm = "Example Investments"
        leaf = "Emerging Markets Equities"
        source = build.document("first", firm)
        first = build.call(source, leaf, "O", "We prefer emerging markets.", checker_status="unclear")
        build.passages[-1] = replace(
            build.passages[-1], checker=replace(build.passages[-1].checker, supports_view="pass", asset_match="unclear"),
        )
        second = build.call(source, leaf, "O", "We overweight emerging markets.", checker_status="unclear")
        build.passages[-1] = replace(
            build.passages[-1], checker=replace(build.passages[-1].checker, forward_looking="unclear"),
        )
        third = build.call(source, leaf, "O", "We added to emerging markets.", checker_status="unclear")
        missing_source = build.document("second", firm)
        missing = build.call(missing_source, leaf, "O", "We favour emerging markets.", checker_status="missing")
        merged = (second, third, missing)
        decision = build.decision(
            "exact_scope", "reconcile_exact_merge",
            [build.member(first, "winner"), *(build.member(call, "merged") for call in merged)],
            verdict="same_claim", rule="same_view_merge",
        )
        result = build.result(firm, leaf, "O", [first, *merged], decisions=(decision,))
        for call, document in ((second, source), (third, source), (missing, missing_source)):
            build.failure("merged_by_reconcile", document=document, call=call, related=result, decision=decision)
        build.failure("checker_error", document=missing_source, chunk_id="checker")
        build.result(firm, "Duration", "O", [
            build.call(missing_source, "Duration", "O", "Yields may decline by 30 bp.", basis="forecast_delta", checker_status="missing"),
        ])
        build.result(firm, "Long-Dated Bonds", "O", [
            build.call(source, "Long-Dated Bonds", "O", "We expect a rally in long bonds.", basis="inferred", checker_status="off"),
        ])
        build.result(firm, "US Large Cap", "O", [build.call(source, "US Large Cap", "O", "We prefer large caps.")])
        data = build.finish()

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "results.json"
            path.write_text(results.dumps(data), encoding="utf-8")
            report = export(path, root / "client")
            columns, rows = read_csv(report["output_csv"], spreadsheet_escaped=True)
            self.assertEqual(["review_flag", "Basis", "Checker doubt"], columns[-3:])
            self.assertEqual(list(CLIENT_COLUMNS), columns)
            expected = [("Stated", "Direction; Stance; Asset scope"), ("Forecast", "Not checked"),
                        ("Inferred", ""), ("Stated", "")]
            self.assertEqual(expected, [(row["Basis"], row["Checker doubt"]) for row in rows])
            with Path(report["output_xlsx"]).open("rb") as stream:
                workbook = load_workbook(stream, read_only=True)
                try:
                    header, *contents = workbook.active.values
                    self.assertEqual(tuple(columns), header)
                    self.assertEqual(expected, [tuple(value or "" for value in row[-2:]) for row in contents])
                finally:
                    workbook.close()

    def test_uncertain_rows_omit_stance_from_checker_doubt(self) -> None:
        from marketsrecon import results
        from tests.results_support import SyntheticBuilder

        build = SyntheticBuilder()
        source = build.document("outlook", "Example Investments")
        cases = (
            ("US Large Cap", "The outlook depends on which scenario plays out.", "pass", "pass"),
            ("Duration", "Duration may outperform if policy changes.", "unclear", "unclear"),
        )
        for leaf, quote, direction, asset in cases:
            call = build.call(source, leaf, "UNCERTAIN", quote, checker_status="unclear",
                              checker_answers=(direction, "unclear", asset))
            build.result(source.firm, leaf, "UNCERTAIN", [call])

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "results.json"
            path.write_text(results.dumps(build.finish()), encoding="utf-8")
            report = export(path, root / "client")
            _, rows = read_csv(report["output_csv"], spreadsheet_escaped=True)
            self.assertEqual(
                [("UNCERTAIN", ""), ("UNCERTAIN", "Direction; Asset scope")],
                [(row["View"], row["Checker doubt"]) for row in rows],
            )

    def test_invalid_results_fail_before_writing(self) -> None:
        from marketsrecon import results

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "results.json"
            path.write_text("{}", encoding="utf-8")
            with self.assertRaises(results.ResultsValidationError):
                export(path, root / "client")
            self.assertFalse((root / "client").exists())


if __name__ == "__main__":
    unittest.main()
