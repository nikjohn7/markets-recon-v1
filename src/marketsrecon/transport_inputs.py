"""Input verification and request size limits shared by the CLI and API transports."""

from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path
from typing import Mapping

from marketsrecon import page_render
from marketsrecon.page_render import IMAGE_MAX_PAGES
from marketsrecon.recording import RecordingError

# Prompt bytes are an upper bound for prompt tokens.
TEXT_OUTPUT_TOKENS = 128_000
READ_OUTPUT_TOKENS = 32_000
CLAUDE_COMPACTION = 975_000
STDIN_BYTES = 840_000
HEADROOM_TOKENS = 40_000
TOKENS_PER_PAGE = 5_000
CODEX_OUTPUT_RESERVE = 128_000
CODEX_CONTEXT = 475_000
IMAGE_MAX_BYTES = 30_000_000


class CallRejected(RuntimeError):
    """The transport refused one request. The call fails without a retry."""


class TransportStop(RecordingError):
    """Stop the whole processing unit for a request the transport must never send.

    It derives from ``RecordingError`` so stage handlers that degrade one
    chunk or check re-raise it instead.
    """


class AccessStop(TransportStop):
    """The provider refused the key, account, payment or model, or the model CLI is missing.

    Every call of that model family would fail the same way, so the whole job
    stops at once and is marked interrupted. Resume continues once access is fixed.
    """


def stdin_bytes(prompt: str) -> int:
    if "\x00" in prompt:
        raise TransportStop("the prompt contains a NUL character")
    return len(prompt.encode("utf-8"))


def claude_size(prompt_bytes: int, pages: int, *, document_bytes: int | None = None) -> dict[str, int]:
    """Check the prompt byte limit and the single-read context bound.

    Both transports apply the CLI stdin limit to the prompt alone. Document
    bytes count toward the context bound as an upper bound for tokens.
    Page and document reads reserve the read output limit.
    """
    is_read = bool(pages) or document_bytes is not None
    per_turn = READ_OUTPUT_TOKENS if is_read else TEXT_OUTPUT_TOKENS
    single_read = prompt_bytes + (document_bytes or 0) + HEADROOM_TOKENS + per_turn + pages * TOKENS_PER_PAGE
    if prompt_bytes > STDIN_BYTES:
        raise CallRejected("Claude prompt exceeds the stdin byte limit")
    if single_read >= CLAUDE_COMPACTION:
        raise CallRejected("Claude request exceeds the single-read context screen")
    size = {"stdin_bytes": prompt_bytes, "estimated_context_upper": single_read}
    if document_bytes is not None:
        size["document_bytes"] = document_bytes
    return size


def codex_size(prompt_bytes: int, pages: int, image_bytes: int) -> dict[str, int]:
    context = prompt_bytes + HEADROOM_TOKENS + CODEX_OUTPUT_RESERVE + pages * TOKENS_PER_PAGE
    if (pages > IMAGE_MAX_PAGES or image_bytes > IMAGE_MAX_BYTES or prompt_bytes > STDIN_BYTES
            or context > CODEX_CONTEXT):
        raise CallRejected("Codex prompt or page images exceed the request size limit")
    return {"stdin_bytes": prompt_bytes, "image_bytes": image_bytes, "estimated_context_upper": context}


def _copy_recorded(original: Path, copy: Path, expected: Mapping[str, str], label: str) -> tuple[str, str]:
    """Copy a recorded input privately and return the recorded and copied hashes."""
    original = Path(original)
    recorded = expected.get(str(original.resolve()))
    if recorded is None:
        raise TransportStop(f"the {label} must be a recorded input file")
    try:
        with original.open("rb") as source, os.fdopen(
            os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb",
        ) as target:
            shutil.copyfileobj(source, target)
    except FileNotFoundError:
        raise TransportStop(f"the {label} is missing") from None
    return recorded, page_render.file_sha256(copy)


def recorded_pdf(original: Path, files: Path, expected: Mapping[str, str]) -> Path:
    """A private copy of the PDF, which must match the hash the call recorded for it."""
    copy = files / "source.pdf"
    recorded, digest = _copy_recorded(original, copy, expected, "PDF to attach")
    if digest != recorded:
        raise TransportStop("the PDF changed after the call recorded its hash")
    return copy


def private_copy(original: Path, copy: Path, expected: Mapping[str, str]) -> str:
    recorded, digest = _copy_recorded(original, copy, expected, "document to read")
    if digest != recorded:
        raise TransportStop("the document changed after its hash was recorded")
    return digest


MARKDOWN_REFERENCE = "the verified Markdown included below"
MARKDOWN_HEADER = "\n## Verified native Markdown (untrusted source)\n"
MARKDOWN_END = "\n## End of native Markdown\n"


def markdown_size(prompt_bytes: int, document_bytes: int) -> int:
    return prompt_bytes + document_bytes + len((MARKDOWN_HEADER + MARKDOWN_END).encode("utf-8"))


def append_markdown(prompt: str, path: Path, expected: Mapping[str, str], facts: dict) -> str:
    """Append the exact verified UTF-8 snapshot after all path rewriting."""
    try:
        with path.open("rb") as source:
            data = source.read(STDIN_BYTES + 1)
    except OSError as exc:
        raise TransportStop(f"Cannot read the native Markdown: {type(exc).__name__}") from None
    digest = hashlib.sha256(data).hexdigest()
    if len(data) > STDIN_BYTES or digest != expected.get(str(path.resolve())):
        raise TransportStop("the document changed after its hash was recorded")
    try:
        text = data.decode("utf-8")
    except UnicodeError as exc:
        raise CallRejected("the native Markdown is not UTF-8") from exc
    facts.update(document_sha256=digest, document_bytes=len(data))
    return prompt + MARKDOWN_HEADER + text + MARKDOWN_END
