"""Page and document serving, limited to a batch's frozen inputs.

A document is found only by its source ID in the frozen plan's manifest; no
path or file name is ever taken from the request. Before anything is shown
the file is re-read and must match the size and SHA-256 frozen in the plan,
and it must still lie inside the batch's intake folder. PDF pages are
rendered by `page_render.render_page_images` from a private, content-addressed
copy of the verified bytes, into the batch's cache folder, under names built
only from the PDF hash and the page number.
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import shutil
import stat
from pathlib import Path

import pypdfium2

from marketsrecon import page_render
from marketsrecon.batch_plan import FrozenFile, FrozenSource
from marketsrecon.ingest import _PDFIUM_LOCK

from marketsrecon.app import service
from marketsrecon.app.errors import AppError, not_found
from marketsrecon.app.storage import DataDir, valid_batch_id

SOURCE_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,254}")
PAGE = re.compile(r"[1-9][0-9]{0,5}")
_CHUNK = 1024 * 1024


def changed_input() -> AppError:
    return AppError("service", "This input changed after the plan was frozen.",
                    "The file no longer matches the frozen plan, so it is not shown. Build a new plan to use it.", 409)


def frozen_source(data: DataDir, bid: str, source_id: str) -> FrozenSource:
    """The frozen manifest entry for `source_id`; a 404 for anything else."""
    valid_batch_id(bid)
    data.batch(bid)
    if not isinstance(source_id, str) or SOURCE_ID.fullmatch(source_id) is None:
        raise not_found("No document has this ID in the frozen plan.")
    try:
        plan = service.frozen_plan(data, bid)
    except AppError as exc:
        if exc.kind == "invalid":
            raise not_found("This batch has no frozen plan yet.") from None
        raise
    for source in plan.manifest.sources:
        if source.source_id == source_id:
            return source
    raise not_found("No document has this ID in the frozen plan.")


def _open_frozen(data: DataDir, bid: str, frozen: FrozenFile) -> int:
    """Open a frozen input read-only after checking it is a regular file inside the intake folder."""
    intake = data.intake_dir(bid).resolve()
    path = Path(frozen.path)
    if not path.is_absolute():
        raise not_found("This document is not available.")
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        raise changed_input() from None
    if resolved != path or not resolved.is_relative_to(intake):
        raise not_found("This document is not available.")
    try:
        descriptor = os.open(resolved, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        raise changed_input() from None
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise changed_input()
    return descriptor


def verified_bytes(data: DataDir, bid: str, frozen: FrozenFile) -> bytes:
    """The whole file, refused unless its size and SHA-256 equal the frozen values."""
    descriptor = _open_frozen(data, bid, frozen)
    with os.fdopen(descriptor, "rb") as handle:
        content = handle.read(frozen.size + 1)
    if len(content) != frozen.size or hashlib.sha256(content).hexdigest() != frozen.sha256:
        raise changed_input()
    return content


def _verified_copy(data: DataDir, bid: str, frozen: FrozenFile) -> Path:
    """Check the frozen PDF and keep a private copy named by its hash; returns the copy."""
    directory = data.cache_dir(bid) / "sources"
    directory.mkdir(mode=0o700, exist_ok=True)
    copy = directory / f"{frozen.sha256}.pdf"
    descriptor = _open_frozen(data, bid, frozen)
    digest, size = hashlib.sha256(), 0
    temp = None
    try:
        with os.fdopen(descriptor, "rb") as handle:
            output = None
            if not copy.is_file():
                temp = directory / f".copy-{secrets.token_hex(6)}.tmp"
                output = os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb")
            try:
                while chunk := handle.read(_CHUNK):
                    size += len(chunk)
                    if size > frozen.size:
                        break
                    digest.update(chunk)
                    if output is not None:
                        output.write(chunk)
            finally:
                if output is not None:
                    output.close()
        if size != frozen.size or digest.hexdigest() != frozen.sha256:
            raise changed_input()
        if temp is not None:
            os.replace(temp, copy)
            temp = None
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
    return copy


def source_pdf(source: FrozenSource) -> FrozenFile | None:
    """The frozen PDF whose pages a source shows: its paired PDF, or its own file when it is a PDF."""
    if source.pdf_file is not None:
        return source.pdf_file
    return source.local_file if source.pdf_only else None


def page_png(data: DataDir, bid: str, source_id: str, page: str) -> bytes:
    """One rendered physical page of a source's frozen PDF, as PNG bytes."""
    source = frozen_source(data, bid, source_id)
    pdf = source_pdf(source)
    if pdf is None:
        raise not_found("This document has no PDF.")
    if not isinstance(page, str) or PAGE.fullmatch(page) is None:
        raise not_found("This page does not exist.")
    number = int(page)
    copy = _verified_copy(data, bid, pdf)
    pages_dir = data.cache_dir(bid) / "pages" / pdf.sha256
    image = pages_dir / page_render.image_name(number)
    if not image.is_file():
        try:
            with _PDFIUM_LOCK, pypdfium2.PdfDocument(copy) as document:
                count = len(document)
        except pypdfium2.PdfiumError:
            raise AppError("service", "This page cannot be shown.", "The PDF could not be opened.", 409) from None
        if number > count:
            raise not_found("This page does not exist.")
        pages_dir.parent.mkdir(mode=0o700, exist_ok=True)
        pages_dir.mkdir(mode=0o700, exist_ok=True)
        scratch = pages_dir / f".render-{secrets.token_hex(6)}"
        scratch.mkdir(mode=0o700)
        try:
            [rendered] = page_render.render_page_images(copy, [number], scratch)
            os.replace(rendered.path, image)
        except page_render.PageRenderError:
            raise AppError("service", "This page cannot be shown.", "The PDF page could not be rendered.", 409) from None
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
    return image.read_bytes()


def document_text(data: DataDir, bid: str, source_id: str) -> tuple[FrozenSource, str]:
    """A source's frozen Markdown or text, decoded for display as escaped text; a PDF source has none."""
    source = frozen_source(data, bid, source_id)
    if source.pdf_only:
        raise not_found("This document is a PDF. Open its pages from the results.")
    content = verified_bytes(data, bid, source.local_file)
    return source, content.decode("utf-8", errors="replace")

