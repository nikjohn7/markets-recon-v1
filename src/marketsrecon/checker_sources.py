"""Select bounded, located excerpts from captured source text for the checker."""

from __future__ import annotations

import re
from collections.abc import Callable
from functools import partial

from marketsrecon.confidence import (
    EVIDENCE_CONTEXT_CHAR_CAP,
    artifact_quote_locations,
    find_text_quote,
    normalize_artifact_text,
    normalize_quote_text,
)
from marketsrecon.confidence import _paragraphs as paragraph_bounds
from marketsrecon.schemas import CandidateCall


_TEXT_CHUNK = re.compile(r"char:(\d+)-(\d+)")
_ASSET_WORD = re.compile(r"[^\W_]+")
_OTHER_PASSAGE_CHAR_CAP = 600
_CHUNK_HEADING = "chunk_start_heading"
_PREVIOUS_PARAGRAPH = "previous_chunk_paragraph"
_normalize_paragraph_quote = partial(normalize_quote_text, preserve_tokens=True)


def _normalized_location(text: str, quote: str, start: int, end: int) -> tuple[int, int] | None:
    """Narrow a normalized match to the source offsets without emitting normalized text."""
    low, high = start, end
    while low < high:
        middle = (low + high) // 2
        if quote in normalize_quote_text(text[start:middle]):
            high = middle
        else:
            low = middle + 1
    match_end = low
    low, high = start, match_end
    while low < high:
        middle = (low + high + 1) // 2
        if quote in normalize_quote_text(text[middle:match_end]):
            low = middle
        else:
            high = middle - 1
    if quote in normalize_quote_text(text[low:match_end]):
        return low, match_end
    return None


def _locate_spans(
    text: str, spans: tuple[str, ...], start: int, end: int, *, preserve_tokens: bool = False,
) -> list[tuple[int, int]]:
    """Locate the proposed spans in order without substituting text from elsewhere."""
    if preserve_tokens:
        raw_matches = _locate_text_spans(text, spans, start, end, normalized=False)
        return raw_matches or _locate_text_spans(text, spans, start, end, normalized=True)
    cursor = start
    matches = []
    for raw_span in spans:
        span = raw_span.strip()
        if not span:
            return []
        position = text.find(span, cursor, end)
        if position >= 0:
            cursor = position + len(span)
        else:
            normalized = normalize_quote_text(span)
            if not normalized or normalized not in normalize_quote_text(text[cursor:end]):
                return []
            located = _normalized_location(text, normalized, cursor, end)
            if located is None:
                return []
            position, cursor = located
        matches.append((position, cursor))
    return matches


def _locate_text_spans(
    text: str, spans: tuple[str, ...], start: int, end: int, *, normalized: bool,
) -> list[tuple[int, int]]:
    cursor = start
    matches = []
    for raw_span in spans:
        span = raw_span.strip()
        if normalized:
            span = normalize_quote_text(span, preserve_tokens=True)
            located = _normalized_text_location(text, span, cursor, end)
            if located is None:
                return []
            position, cursor = located
        else:
            position = find_text_quote(text, span, cursor, end)
            if position < 0:
                return []
            cursor = position + len(span)
        matches.append((position, cursor))
    return matches


def _normalized_text_location(text: str, quote: str, start: int, end: int) -> tuple[int, int] | None:
    """Locate a whole-token normalized match and recover its raw offsets."""
    normalized = _normalize_paragraph_quote(text[start:end])
    position = find_text_quote(normalized, quote)
    if position < 0:
        return None
    return _raw_location(text, start, end, normalized, position, position + len(quote), _normalize_paragraph_quote)


def _raw_location(
    text: str, start: int, end: int, normalized: str, position: int, target_end: int,
    normalize: Callable[[str], str],
) -> tuple[int, int] | None:
    quote = normalized[position:target_end]
    match_start = _prefix_at_normalized_offset(text, start, end, position + 1, normalize) - 1
    match_end = _prefix_at_normalized_offset(text, start, end, target_end, normalize)
    if normalize(text[match_start:match_end]) == quote:
        return match_start, match_end

    # A combining character can change the final normalized character
    # without changing the prefix's normalized length.
    if target_end < len(normalized):
        match_end = _prefix_at_normalized_offset(text, start, end, target_end + 1, normalize) - 1
    else:
        match_end = end
    match_end = match_start + len(text[match_start:match_end].rstrip())
    if normalize(text[match_start:match_end]) != quote:
        return None
    return match_start, match_end


def _prefix_at_normalized_offset(
    text: str, start: int, end: int, target: int, normalize: Callable[[str], str],
) -> int:
    low, high = start, end
    while low < high:
        middle = (low + high) // 2
        if len(normalize(text[start:middle])) >= target:
            high = middle
        else:
            low = middle + 1
    return low


def _locate_artifact_spans(
    text: str, spans: tuple[str, ...], start: int, end: int,
) -> list[tuple[int, int]]:
    normalized = normalize_artifact_text(text[start:end])
    matches = []
    for left, right in artifact_quote_locations(normalized, spans):
        mapped = _raw_location(text, start, end, normalized, left, right, normalize_artifact_text)
        if mapped is None:
            return []
        matches.append(mapped)
    return matches


def _window(
    paragraphs: list[tuple[int, int]], start: int, end: int, cap: int
) -> tuple[int, int]:
    first = next(i for i, bounds in enumerate(paragraphs) if bounds[1] >= start)
    last = next(i for i, bounds in enumerate(paragraphs) if bounds[1] >= end)
    left = paragraphs[max(0, first - 1)][0]
    right = paragraphs[min(len(paragraphs) - 1, last + 1)][1]
    cap = max(cap, end - start)
    if right - left <= cap:
        return left, right
    padding = max(0, (cap - (end - start)) // 2)
    left = max(left, min(start - padding, right - cap))
    return left, left + cap


def _asset_pattern(candidate: CandidateCall) -> re.Pattern[str] | None:
    """Match either proposed asset label by words, independent of its proposed view."""
    names = [candidate.sub_asset_raw, candidate.sub_asset_class]
    phrases = {
        r"[^\w]+".join(re.escape(word) for word in _ASSET_WORD.findall(name))
        for name in names
    } - {""}
    if not phrases:
        return None
    alternatives = "|".join(sorted(phrases, key=lambda phrase: (-len(phrase), phrase)))
    return re.compile(rf"(?<!\w)(?:{alternatives})(?!\w)", re.I)


def _related_passages(
    text: str,
    paragraphs: list[tuple[int, int]],
    excluded: list[tuple[int, int]],
    asset: re.Pattern[str] | None,
):
    if asset is None:
        return
    excluded = sorted(excluded)
    for start, end in paragraphs:
        for left, right in _uncovered(start, end, excluded):
            last_end = left
            for match in asset.finditer(text, left, right):
                if match.start() < last_end:
                    continue
                window_start = max(
                    last_end, min(match.start() - _OTHER_PASSAGE_CHAR_CAP // 2, right - _OTHER_PASSAGE_CHAR_CAP)
                )
                last_end = min(right, window_start + _OTHER_PASSAGE_CHAR_CAP)
                yield window_start, last_end


def _uncovered(start: int, end: int, excluded: list[tuple[int, int]]):
    cursor = start
    for left, right in excluded:
        if left >= end:
            break
        if cursor < left:
            yield cursor, left
        cursor = max(cursor, right)
    if cursor < end:
        yield cursor, end


def _local_passages(
    paragraphs: list[tuple[int, int]], matches: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    if not matches:
        return []
    allowance = EVIDENCE_CONTEXT_CHAR_CAP // len(matches)
    return list(dict.fromkeys(_window(paragraphs, start, end, allowance) for start, end in matches))


def _sample_related(passages: list, limit: int) -> list:
    """Spread a bounded selection over the matching passages in source order."""
    if limit <= 0:
        return []
    if len(passages) <= limit:
        return passages
    if limit == 1:
        return [passages[len(passages) // 2]]
    return [passages[i * (len(passages) - 1) // (limit - 1)] for i in range(limit)]


def text_passages(
    candidate: CandidateCall,
    snapshot: str,
    paragraphs: list[tuple[int, int]],
    *,
    related_limit: int,
    heading_spans: tuple[tuple[int, int], ...] = (),
    carry_span: tuple[int, int] | None = None,
) -> tuple[list[dict[str, str]], bool]:
    """Locate the quote in its analyzed chunk and select nearby and same-asset text."""
    start, end = candidate.chunk_char_start, candidate.chunk_char_end
    if start is None or end is None:
        chunk = _TEXT_CHUNK.fullmatch(candidate.chunk_id)
        if chunk is None:
            return [], False
        start, end = map(int, chunk.groups())
        end = min(end, len(snapshot))
    if not 0 <= start < end <= len(snapshot):
        return [], False
    if candidate.paragraph_chunk and candidate.evidence_kind != "prose":
        matches = _locate_artifact_spans(snapshot, candidate.evidence_spans, start, end)
    else:
        matches = _locate_spans(
            snapshot, candidate.evidence_spans, start, end, preserve_tokens=candidate.paragraph_chunk,
        )
    windows = _local_passages(paragraphs, matches)
    if not windows:
        windows = [(start, min(end, start + EVIDENCE_CONTEXT_CHAR_CAP))]
    local = [(max(left, start), min(right, end)) for left, right in windows]
    leftmost = min(left for left, _ in windows)
    rightmost = max(right for _, right in windows)
    adjacent = []
    if leftmost < start:
        adjacent.append((leftmost, start))
    if end < rightmost:
        adjacent.append((end, rightmost))
    carried_context = {}
    if candidate.paragraph_chunk:
        carried_context = _carried_passages(heading_spans, carry_span, start, related_limit)
        adjacent = [
            (max(left, right - _OTHER_PASSAGE_CHAR_CAP), right) if right <= start
            else (left, min(right, left + _OTHER_PASSAGE_CHAR_CAP))
            for adjacent_start, adjacent_end in adjacent
            for left, right in _uncovered(adjacent_start, adjacent_end, sorted(carried_context))
        ]
        adjacent = [(left, right) for left, right in adjacent if snapshot[left:right].strip()][
            :related_limit - len(carried_context)
        ]
    excluded = windows + list(carried_context)
    matches_elsewhere = list(_related_passages(snapshot, paragraphs, excluded, _asset_pattern(candidate)))
    related = list(carried_context) + adjacent
    related += _sample_related(matches_elsewhere, related_limit - len(related))
    ranges = sorted(set(
        [(left, right, "primary") for left, right in local]
        + [(left, right, "related") for left, right in related]
    ))
    located = []
    for left, right, role in ranges:
        entry = {"locator": f"char:{left}-{right}", "text": snapshot[left:right], "role": role}
        if kind := carried_context.get((left, right)):
            entry["context_kind"] = kind
        located.append(entry)
    return located, bool(matches)


def _carried_passages(
    heading_spans: tuple[tuple[int, int], ...], carry_span: tuple[int, int] | None,
    chunk_start: int, limit: int,
) -> dict[tuple[int, int], str]:
    if limit <= 0:
        return {}
    context = {}
    if carry_span is not None:
        left, right = carry_span
        if 0 <= left < right <= chunk_start:
            context[(max(left, right - _OTHER_PASSAGE_CHAR_CAP), right)] = _PREVIOUS_PARAGRAPH
    headings = [(left, min(right, left + _OTHER_PASSAGE_CHAR_CAP))
                for left, right in heading_spans if 0 <= left < right <= chunk_start]
    first_heading = max(0, len(headings) - (limit - len(context)))
    context.update(dict.fromkeys(headings[first_heading:], _CHUNK_HEADING))
    return context


def _passage_position(passage: dict[str, str]) -> tuple[int, int, int, int]:
    """Sort key: text offsets first, then physical PDF pages; primary before related."""
    role = 0 if passage["role"] == "primary" else 1
    chunk = _TEXT_CHUNK.fullmatch(passage["locator"])
    if chunk is not None:
        return 0, int(chunk.group(1)), int(chunk.group(2)), role
    return 1, int(passage["locator"].removeprefix("p.").strip()), 0, role


def _covered(passage: dict[str, str], other: dict[str, str]) -> bool:
    """Whether `other` already shows all of `passage`. A partial overlap still
    adds text, which may be the very sentence that matters."""
    first, second = _TEXT_CHUNK.fullmatch(passage["locator"]), _TEXT_CHUNK.fullmatch(other["locator"])
    if first is not None and second is not None:
        return int(second.group(1)) <= int(first.group(1)) and int(first.group(2)) <= int(second.group(2))
    if first is None and second is None and passage["locator"] == other["locator"]:
        return passage["text"] in other["text"]
    return False


def _touches(passage: dict[str, str], primary: dict[str, str]) -> bool:
    first, second = _TEXT_CHUNK.fullmatch(passage["locator"]), _TEXT_CHUNK.fullmatch(primary["locator"])
    if first is None or second is None:
        return False
    return first.group(2) == second.group(1) or first.group(1) == second.group(2)


def with_peer_passages(
    passages: list[dict[str, str]],
    peers: list[dict[str, str]],
    *,
    related_limit: int,
    excluded_locators: frozenset[str] = frozenset(),
) -> list[dict[str, str]]:
    """Put other located evidence for the same leaf ahead of word matches.

    `peers` are the located primary passages of the source's other proposed
    calls on this leaf, as verbatim source text. Only their text and location
    are passed on, never the other calls' views, so the checker still judges
    what the source says. Keep the nearest governing heading and previous
    paragraph alongside an eligible peer when the budget allows. Additional
    headings can yield a slot under pressure. Adjacent excerpts take priority
    over peers, and peers get preference over word matches.
    """
    kept = [passage for passage in passages if passage["role"] == "primary"]
    others = [passage for passage in passages if passage["role"] == "related"]
    carried = [passage for passage in others if "context_kind" in passage]
    nearby = [passage for passage in others if "context_kind" not in passage]
    adjacent = [passage for passage in nearby if any(_touches(passage, primary) for primary in kept)]
    ancestors = [passage for passage in carried if passage["context_kind"] == _CHUNK_HEADING][:-1]
    if ancestors and len(carried) + len(adjacent) == related_limit and any(
        passage["locator"] not in excluded_locators
        and not any(_covered(passage, other) for other in (*kept, *carried, *adjacent))
        for passage in peers
    ):
        carried.remove(ancestors[0])
    related: list[dict[str, str]] = []
    for passage in [*carried, *adjacent, *peers, *(p for p in nearby if p not in adjacent)]:
        if len(related) >= related_limit:
            break
        if passage["locator"] in excluded_locators:
            continue
        if any(_covered(passage, other) for other in (*kept, *related)):
            continue
        related.append(passage if passage in carried else {
            "locator": passage["locator"], "text": passage["text"], "role": "related",
        })
    return sorted([*kept, *related], key=_passage_position)


def _pdf_quote_spans(
    candidate: CandidateCall,
    page_texts: dict[int, str],
    cited_pages: tuple[int, ...],
) -> list[tuple[int, int, int]]:
    local: list[tuple[int, int, int]] = []
    # Match an elided quote's spans in source order, even when they cross pages.
    match_pages = sorted(cited_pages)
    cursor = 0
    for span in candidate.evidence_spans:
        while match_pages:
            page = match_pages[0]
            text = page_texts.get(page, "")
            matches = _locate_spans(text, (span,), cursor, len(text))
            if matches:
                start, cursor = matches[0]
                local.append((page, start, cursor))
                break
            match_pages.pop(0)
            cursor = 0
        else:
            return []
    return local


def pdf_passages(
    candidate: CandidateCall,
    page_texts: dict[int, str],
    cited_pages: tuple[int, ...],
    *,
    related_limit: int,
) -> tuple[list[dict[str, str]], bool]:
    """Locate proposed prose on cited pages and include other scoped clean excerpts."""
    local = _pdf_quote_spans(candidate, page_texts, cited_pages)
    indexed = {page: paragraph_bounds(text) for page, text in page_texts.items()}
    allowance = EVIDENCE_CONTEXT_CHAR_CAP // max(1, len(local))
    windows = list(dict.fromkeys(
        (page, *_window(indexed[page], start, end, allowance)) for page, start, end in local
    ))
    asset = _asset_pattern(candidate)
    related = []
    for page, paragraphs in sorted(indexed.items()):
        # Text from a cited page without a located primary is not a substitute
        # for the original page image requested for that citation.
        if not local and page in candidate.cited_pages:
            continue
        excluded = [(left, right) for p, left, right in windows if p == page]
        for left, right in _related_passages(page_texts[page], paragraphs, excluded, asset):
            related.append((page, left, right, "related"))
    passages = [(page, left, right, "primary") for page, left, right in windows]
    passages += _sample_related(related, related_limit)
    return [
        {"locator": f"p. {page}", "text": page_texts[page][left:right], "role": role}
        for page, left, right, role in sorted(passages)
    ], bool(local)
