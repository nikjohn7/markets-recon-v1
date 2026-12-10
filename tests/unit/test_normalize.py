import unittest
from marketsrecon import normalize as ev

class FirmNormalizationTest(unittest.TestCase):
    def test_dots_commas_case_and_spacing_folded(self) -> None:
        self.assertEqual(
            ev.normalize_firm("J.P. Morgan Asset Management"),
            ev.normalize_firm("JP Morgan  Asset Management"),
        )
        self.assertEqual(ev.normalize_firm("PIMCO"), ev.normalize_firm("Pimco"))
        self.assertEqual(ev.normalize_firm(" Schroders "), "schroders")

    def test_distinct_firms_stay_distinct(self) -> None:
        self.assertNotEqual(
            ev.normalize_firm("Aberdeen Investments"),
            ev.normalize_firm("AllianceBernstein"),
        )


class TokenOverlapTest(unittest.TestCase):
    def test_shared_tokens_score_partial(self) -> None:
        # "India Equities" vs "Asia Equities" share "equities" of 3 unique tokens.
        self.assertAlmostEqual(
            ev.token_overlap("India Equities", "Asia Equities"), 1 / 3, places=3
        )

    def test_general_stopword_ignored(self) -> None:
        # "Equities - General" reduces to {equities}; matches "Global Equities"
        # on that token only.
        self.assertEqual(ev.token_overlap("Equities - General", "Global Equities"), 0.5)

    def test_no_overlap_is_zero(self) -> None:
        self.assertEqual(ev.token_overlap("Oil", "Gold/Precious"), 0.0)
