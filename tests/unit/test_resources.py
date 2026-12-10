"""Engine resources are loaded from the installed package, independent of cwd."""
import unittest
from pathlib import Path

from marketsrecon import preflight, provenance, reconcile, run, sharedevidence, summarize
from marketsrecon.resources import PACKAGE_ROOT, PROMPTS_DIR, TAXONOMY_DIR
from marketsrecon.taxonomy import DEFAULT_TAXONOMY_CSV, Taxonomy


class InstalledResourcesTest(unittest.TestCase):
    def test_taxonomy_and_every_prompt_constant_resolve_in_package(self) -> None:
        self.assertEqual(PACKAGE_ROOT / "taxonomy", TAXONOMY_DIR)
        self.assertEqual(PACKAGE_ROOT / "prompts", PROMPTS_DIR)
        self.assertEqual(TAXONOMY_DIR, DEFAULT_TAXONOMY_CSV.parent)
        self.assertEqual(396, len(Taxonomy.from_csv()))
        found = []
        for module in (run, preflight, reconcile, sharedevidence, summarize):
            for name, value in vars(module).items():
                if name.endswith("_PROMPT") or name == "CONVENTIONS_FILE":
                    with self.subTest(module=module.__name__, name=name):
                        self.assertIsInstance(value, Path)
                        self.assertEqual(PROMPTS_DIR, value.parent)
                        self.assertTrue(value.is_file())
                        found.append(value.name)
        self.assertIn("analyze_qualifiers.md", found)
        self.assertIn("analyze_qualifiers_revised.md", found)
        self.assertIn("verify_qualifiers_visual.md", found)
        self.assertNotIn("reconcile_conflict.md", found)
        self.assertEqual(16, len(set(found)))

    def test_provenance_hashes_packaged_prompt_and_taxonomy_assets(self) -> None:
        info = provenance.collect()
        self.assertIn("taxonomy/Asset Class List - Locked.csv", info["files"])
        self.assertIn("prompts/analyze_chunk.md", info["files"])
        self.assertIn("run.py", info["files"])
        self.assertNotIn("prompts/REGISTRY.md", info["files"])
