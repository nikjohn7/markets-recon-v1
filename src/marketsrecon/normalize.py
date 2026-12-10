"""Shared exact join keys and advisory token overlap, extracted from eval."""
from __future__ import annotations

import re
import unicodedata

_LEAF_STOPWORDS = frozenset(
    {"the", "and", "of", "a", "an", "for", "to", "in", "-", "/", "general"}
)


def normalize_firm(name: str) -> str:
    """Fold a firm name to a join key.

    NFKC, lowercased, with dots/commas removed and whitespace collapsed. This
    makes "J.P. Morgan Asset Management" and "JP Morgan Asset Management" (or
    "PIMCO"/"Pimco") join, while never merging genuinely distinct firms. Applied
    identically to both the output and the ground-truth side.
    """
    text = unicodedata.normalize("NFKC", name).lower()
    text = text.replace(".", "").replace(",", "")
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def leaf_key(leaf: str) -> str:
    """The leaf half of the join key: stripped, exact otherwise.

    Leaves must be exact locked taxonomy labels (validation is done separately);
    the join itself is exact-string so a real leaf-name drift shows up as a
    near-leaf suggestion rather than being silently absorbed."""
    return leaf.strip()


def leaf_tokens(leaf: str) -> set[str]:
    """Content tokens of a leaf label for the token-overlap similarity hint."""
    lowered = unicodedata.normalize("NFKC", leaf).lower()
    raw = re.split(r"[^a-z0-9]+", lowered)
    return {token for token in raw if token and token not in _LEAF_STOPWORDS}


def token_overlap(left: str, right: str) -> float:
    """Jaccard token overlap between two leaf labels (0.0–1.0).

    A cheap similarity HINT for the human judgment pass - never a match
    decision."""
    a = leaf_tokens(left)
    b = leaf_tokens(right)
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)
