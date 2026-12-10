from __future__ import annotations

import unittest
import tempfile
from pathlib import Path

from marketsrecon.taxonomy import EXPECTED_LEAF_COUNT, Taxonomy, TaxonomyError, UnknownTaxonomyLabel


class TaxonomyTest(unittest.TestCase):
    def test_truncated_row_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "taxonomy.csv"
            path.write_text("Number,Sub-Asset Class,Asset Class Category,Asset Class,Canva Groupings\n1,Example,Category\n")
            with self.assertRaises(TaxonomyError):
                Taxonomy.from_csv(path, expected_leaf_count=None)
    @classmethod
    def setUpClass(cls) -> None:
        cls.taxonomy = Taxonomy.from_csv()

    def test_locked_taxonomy_has_396_distinct_leaves(self) -> None:
        labels = self.taxonomy.labels()

        self.assertEqual(EXPECTED_LEAF_COUNT, len(self.taxonomy))
        self.assertEqual(EXPECTED_LEAF_COUNT, len(labels))
        self.assertEqual(EXPECTED_LEAF_COUNT, len(set(labels)))

    def test_every_locked_leaf_round_trips_to_lookup_fields(self) -> None:
        for entry in self.taxonomy:
            with self.subTest(sub_asset_class=entry.sub_asset_class):
                self.assertTrue(self.taxonomy.is_valid_label(entry.sub_asset_class))
                self.assertEqual(entry, self.taxonomy.require_label(entry.sub_asset_class))
                self.assertEqual(
                    {
                        "Sub-Asset Class": entry.sub_asset_class,
                        "Asset Class Category": entry.asset_class_category,
                        "Canva Groupings": entry.canva_groupings,
                        "Asset Class": entry.asset_class,
                    },
                    self.taxonomy.output_fields_for(entry.sub_asset_class),
                )

    def test_known_leaf_lookup_uses_workbook_columns(self) -> None:
        self.assertEqual(
            {
                "Sub-Asset Class": "Taiwan Equities",
                "Asset Class Category": "Equities - EMs",
                "Canva Groupings": "Equities - Geography",
                "Asset Class": "Equities",
            },
            self.taxonomy.output_fields_for("Taiwan Equities"),
        )

    def test_canada_real_estate_uses_north_america_category(self) -> None:
        fields = self.taxonomy.output_fields_for("RE - Canada")
        self.assertEqual("Alts - Real Estate - North America", fields["Asset Class Category"])

    def test_unknown_or_non_exact_labels_are_rejected(self) -> None:
        invalid_labels = [
            "EM equities",
            "Taiwan equities",
            " Taiwan Equities ",
            "Taiwan Equity",
            "",
        ]

        for label in invalid_labels:
            with self.subTest(label=label):
                self.assertFalse(self.taxonomy.is_valid_label(label))
                with self.assertRaises(UnknownTaxonomyLabel):
                    self.taxonomy.require_label(label)


if __name__ == "__main__":
    unittest.main()
