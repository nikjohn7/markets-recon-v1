"""Build the page artifacts a model request reads, without launching anything.

A scoped PDF keeps every physical page number valid: it has the original page
count, the requested pages are imported in place, and every other page is a
blank page of the original size; each requested page must keep its text and
render pixel-identical to the original. Page images are labelled PNG renderings of
single physical pages at a fixed reference size. Both are written exclusively
with private permissions and verified before use, so any transport (a CLI or a
direct API request) can attach them.
"""

from __future__ import annotations

import hashlib
import os
from importlib import metadata
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

import pypdfium2
from PIL import Image, ImageDraw, ImageFont

from marketsrecon.ingest import _PDFIUM_LOCK

IMAGE_MAX_AXIS_PIXELS = 2_048
IMAGE_LABEL_HEIGHT = 46
IMAGE_MAX_PAGES = 5
IMAGE_LABEL_ORIGIN = (12, 10)
IMAGE_LABEL_FONT_SIZE = 24
# Scoped pages are compared to the original at this fixed rendering scale.
VERIFY_RENDER_SCALE = 0.5


class PageRenderError(ValueError):
    """A requested page artifact could not be built or failed verification."""


@dataclass(frozen=True, slots=True)
class RenderedPage:
    path: Path
    page: int
    sha256: str
    width: int
    height: int
    bytes: int


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def library_versions() -> dict[str, str]:
    """Versions of the libraries that render and scope pages, for the call record."""
    return {name: metadata.version(name) for name in ("pypdfium2", "Pillow")}


def image_label(page: int) -> str:
    return f"Physical PDF page {page}"


def image_name(page: int) -> str:
    return f"physical-page-{page:04d}.png"


def _canonical_pages(pages: Sequence[int], page_count: int) -> tuple[int, ...]:
    values = tuple(pages)
    if not values or any(type(page) is not int for page in values):
        raise PageRenderError("page scope must be a non-empty list of page numbers")
    if list(values) != sorted(set(values)):
        raise PageRenderError("page scope must be ascending and unique")
    if values[0] < 1 or values[-1] > page_count:
        raise PageRenderError(f"page scope is outside the PDF's {page_count} physical pages")
    return values


def _page_text(page) -> str:
    with closing(page.get_textpage()) as text:
        return text.get_text_range()


def _page_pixels(page) -> tuple[int, int, bytes]:
    with closing(page.render(scale=VERIFY_RENDER_SCALE)) as bitmap:
        return bitmap.width, bitmap.height, bytes(bitmap.buffer)


def _exclusive(path: Path):
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")


def scoped_pdf(original: Path, pages: Sequence[int], destination: Path) -> str:
    """Write a PDF showing only ``pages`` at their physical positions; return its SHA-256."""
    original, destination = Path(original), Path(destination)
    try:
        with _PDFIUM_LOCK:
            with pypdfium2.PdfDocument(original) as source, pypdfium2.PdfDocument.new() as projected:
                requested = set(_canonical_pages(pages, len(source)))
                for index in range(len(source)):
                    if index + 1 in requested:
                        projected.import_pages(source, [index])
                    else:
                        with closing(source[index]) as page:
                            projected.new_page(*page.get_size()).close()
                with _exclusive(destination) as output:
                    projected.save(output)
                with pypdfium2.PdfDocument(destination) as delivered:
                    if len(delivered) != len(source):
                        raise PageRenderError("scoped PDF lost the physical page numbering")
                    for index in range(len(source)):
                        with closing(delivered[index]) as page, closing(source[index]) as expected:
                            if page.get_size() != expected.get_size():
                                raise PageRenderError("scoped PDF changed a page size")
                            if index + 1 in requested:
                                if _page_text(page) != _page_text(expected):
                                    raise PageRenderError("scoped PDF changed the text of a requested page")
                                if _page_pixels(page) != _page_pixels(expected):
                                    raise PageRenderError("scoped PDF changed the rendered image of a requested page")
                            else:
                                with closing(page.get_textpage()) as text:
                                    empty = text.count_chars() == 0
                                if not empty or list(page.get_objects()):
                                    raise PageRenderError("scoped PDF shows content outside the requested pages")
    except pypdfium2.PdfiumError as exc:
        raise PageRenderError(f"could not build the scoped PDF: {exc}") from exc
    return file_sha256(destination)


def render_page_images(pdf: Path, pages: Sequence[int], directory: Path) -> list[RenderedPage]:
    """Render each page to a labelled RGB PNG that fits the reference size."""
    pdf, directory = Path(pdf), Path(directory)
    if len(tuple(pages)) > IMAGE_MAX_PAGES:
        raise PageRenderError(f"at most {IMAGE_MAX_PAGES} page images can be attached")
    rendered = []
    font = ImageFont.load_default(size=IMAGE_LABEL_FONT_SIZE)
    try:
        with _PDFIUM_LOCK, pypdfium2.PdfDocument(pdf) as document:
            for number in _canonical_pages(pages, len(document)):
                with closing(document[number - 1]) as page:
                    scale = min((IMAGE_MAX_AXIS_PIXELS - IMAGE_LABEL_HEIGHT - 1) / page.get_height(),
                                (IMAGE_MAX_AXIS_PIXELS - 1) / page.get_width())
                    if not scale > 0:
                        raise PageRenderError(f"cannot render physical page {number}")
                    with closing(page.render(scale=scale)) as bitmap:
                        raster = bitmap.to_pil().convert("RGB")
                width, height = raster.size
                label = image_label(number)
                measure = ImageDraw.Draw(Image.new("RGB", (1, 1)))
                label_right = measure.textbbox(IMAGE_LABEL_ORIGIN, label, font=font)[2]
                # A narrow page widens the canvas so the whole label shows.
                canvas_width = max(width, label_right + IMAGE_LABEL_ORIGIN[0])
                if max(canvas_width, height + IMAGE_LABEL_HEIGHT) > IMAGE_MAX_AXIS_PIXELS:
                    raise PageRenderError(f"physical page {number} exceeds the reference image size")
                image = Image.new("RGB", (canvas_width, height + IMAGE_LABEL_HEIGHT), "white")
                image.paste(raster, (0, IMAGE_LABEL_HEIGHT))
                ImageDraw.Draw(image).text(IMAGE_LABEL_ORIGIN, label, fill="black", font=font)
                path = directory / image_name(number)
                with _exclusive(path) as output:
                    image.save(output, "PNG")
                rendered.append(RenderedPage(path, number, file_sha256(path), image.width, image.height,
                                             path.stat().st_size))
    except pypdfium2.PdfiumError as exc:
        raise PageRenderError(f"could not render the PDF pages: {exc}") from exc
    return rendered
