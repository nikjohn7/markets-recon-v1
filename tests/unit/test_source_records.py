import json
import unittest

from marketsrecon import results as rc
from marketsrecon.source_records import SourceRecords, SourceRow, parse_source_records, source_records_json


class SourceRecordsTests(unittest.TestCase):
    def test_roundtrip_preserves_order_and_full_ids(self):
        call = "cal_" + "a" * 32
        row = SourceRow(call, (call,), (), (), ())
        records = SourceRecords((), (), (), (), (), (), (), (row,))
        self.assertEqual(parse_source_records(source_records_json(records)), records)

    def test_strict_shape_and_json(self):
        records = SourceRecords((), (), (), (), (), (), (), ())
        valid_json = source_records_json(records)
        payload = json.loads(valid_json)
        payload["unexpected"] = True
        with self.assertRaises(rc.ResultsValidationError):
            parse_source_records(json.dumps(payload))
        duplicate = valid_json.replace('"rows": []', '"rows": [], "rows": []')
        with self.assertRaisesRegex(rc.ResultsValidationError, "duplicate key"):
            parse_source_records(duplicate)
        nonfinite = valid_json.replace('"rows": []', '"rows": NaN')
        with self.assertRaisesRegex(rc.ResultsValidationError, "non-finite number"):
            parse_source_records(nonfinite)

    def test_rejects_short_id_and_non_list(self):
        records = SourceRecords((), (), (), (), (), (), (), ())
        payload = json.loads(source_records_json(records))
        payload["rows"] = [{"primary_call_id": "cal_a", "contributing_call_ids": [],
                            "displaced_call_ids": [], "decision_ids": [], "review_reasons": []}]
        with self.assertRaises(rc.ResultsValidationError):
            parse_source_records(json.dumps(payload))
        payload["rows"] = {}
        with self.assertRaises(rc.ResultsValidationError):
            parse_source_records(json.dumps(payload))
