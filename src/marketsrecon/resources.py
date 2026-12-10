"""Installed engine assets and the caller's working-directory boundary.

Asset paths never depend on a checkout. Relative input and fallback work paths
use the invocation directory, matching the development CLI's repo-root usage.
"""
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent
PROMPTS_DIR = PACKAGE_ROOT / "prompts"
TAXONOMY_DIR = PACKAGE_ROOT / "taxonomy"

def invocation_root() -> Path:
    """Resolve relative operational paths against the current invocation."""
    return Path.cwd()
