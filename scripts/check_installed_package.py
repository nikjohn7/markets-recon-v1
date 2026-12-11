"""Run from outside the checkout with a fresh installed environment; no models."""
import importlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

from marketsrecon import provenance
from marketsrecon.resources import PACKAGE_ROOT
from marketsrecon.taxonomy import load_taxonomy


MODULES = ("app", "batch_cli", "run", "reconcile", "export", "pagecheck", "pdfinventory", "preflight", "summarize")
DEFERRED = ("eval", "crosscheck", "scout", "datefill")


def main():
    taxonomy = load_taxonomy()
    assert len(taxonomy) == 396
    paths = set()
    for name in (*MODULES, "sharedevidence", "taxonomy"):
        module = importlib.import_module(f"marketsrecon.{name}")
        for key, value in vars(module).items():
            if key.isupper() and isinstance(value, Path) and value.suffix in (".md", ".csv"):
                assert value.is_file(), (name, key, value)
                assert value.is_relative_to(PACKAGE_ROOT), value
                paths.add(value)
    manifest = Path(__file__).resolve().parents[1] / "CURRENT_ASSET_HASHES.json"
    expected_assets = json.loads(manifest.read_text(encoding="utf-8"))
    hashes = provenance.file_hashes()
    assets = {
        f"src/marketsrecon/{path}": digest for path, digest in hashes.items()
        if not path.endswith(".py")
    }
    mismatches = sorted(
        path for path in assets.keys() | expected_assets.keys()
        if assets.get(path) != expected_assets.get(path)
    )
    if mismatches:
        raise SystemExit(f"Package asset hashes differ: {', '.join(mismatches)}")
    if not (PACKAGE_ROOT / "results_schema.json").is_file():
        raise SystemExit("Package is missing the results schema")
    for name in DEFERRED:
        assert importlib.util.find_spec(f"marketsrecon.{name}") is None
    assert not any(f"marketsrecon.{name}" in sys.modules for name in DEFERRED)
    for name in MODULES:
        subprocess.run([sys.executable, "-m", f"marketsrecon.{name}", "--help"], check=True, stdout=subprocess.DEVNULL)
    print(f"PASS: {len(MODULES)} CLI help entry points; 396 leaves; {len(paths)} asset constants; {len(hashes)} provenance inputs; no deferred modules")


if __name__ == "__main__":
    main()
