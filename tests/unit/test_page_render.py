"""Page artifacts built from synthetic PDFs."""

import hashlib
import stat
from contextlib import closing

import pypdfium2
import pytest
from PIL import Image

from marketsrecon import page_render


def synthetic_pdf(path, pages):
    """Write a small PDF; ``pages`` holds (width, height, text) with one text line each."""
    objects = {1: b"<< /Type /Catalog /Pages 2 0 R >>", 3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"}
    kids = []
    for index, (width, height, text) in enumerate(pages):
        content_id, page_id = 4 + 2 * index, 5 + 2 * index
        stream = f"BT /F1 18 Tf 36 {height - 72} Td ({text}) Tj ET".encode("latin-1")
        objects[content_id] = b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream)
        objects[page_id] = (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] "
                            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>").encode()
        kids.append(f"{page_id} 0 R")
    objects[2] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(pages)} >>".encode()
    body, offsets = bytearray(b"%PDF-1.4\n"), {}
    for number in sorted(objects):
        offsets[number] = len(body)
        body += b"%d 0 obj\n%s\nendobj\n" % (number, objects[number])
    xref = len(body)
    body += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    body += b"".join(b"%010d 00000 n \n" % offsets[number] for number in sorted(objects))
    body += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    path.write_bytes(bytes(body))
    return path


MIXED = [(612, 792, "Synthetic page one"), (842, 595, "Synthetic page two"),
         (300, 400, "Synthetic page three"), (612, 792, "Synthetic page four")]


def _pages(path):
    with pypdfium2.PdfDocument(path) as document:
        result = []
        for index in range(len(document)):
            with closing(document[index]) as page, closing(page.get_textpage()) as text:
                result.append((page.get_size(), text.get_text_range().strip(), len(list(page.get_objects()))))
        return result


def test_scoped_pdf_keeps_physical_numbering_and_shows_only_requested_pages(tmp_path):
    original = synthetic_pdf(tmp_path / "source.pdf", MIXED)
    destination = tmp_path / "scoped.pdf"
    digest = page_render.scoped_pdf(original, (2, 4), destination)
    assert digest == hashlib.sha256(destination.read_bytes()).hexdigest()
    assert stat.S_IMODE(destination.stat().st_mode) == 0o600
    pages = _pages(destination)
    assert [size for size, _, _ in pages] == [(612, 792), (842, 595), (300, 400), (612, 792)]
    assert [text for _, text, _ in pages] == ["", "Synthetic page two", "", "Synthetic page four"]
    assert pages[0][2] == pages[2][2] == 0
    with pytest.raises(FileExistsError):
        page_render.scoped_pdf(original, (2,), destination)


@pytest.mark.parametrize("pages", [(), (0,), (5,), (3, 2), (2, 2)])
def test_scoped_pdf_rejects_a_noncanonical_scope(tmp_path, pages):
    original = synthetic_pdf(tmp_path / "source.pdf", MIXED)
    with pytest.raises(page_render.PageRenderError):
        page_render.scoped_pdf(original, pages, tmp_path / "scoped.pdf")


def test_page_images_fit_the_reference_size_with_a_label_band(tmp_path):
    original = synthetic_pdf(tmp_path / "source.pdf", MIXED)
    rendered = page_render.render_page_images(original, (1, 2, 3), tmp_path)
    assert [image.path.name for image in rendered] == [
        "physical-page-0001.png", "physical-page-0002.png", "physical-page-0003.png"]
    for image, (width, height, _) in zip(rendered, MIXED):
        assert image.sha256 == hashlib.sha256(image.path.read_bytes()).hexdigest()
        assert image.bytes == image.path.stat().st_size
        assert stat.S_IMODE(image.path.stat().st_mode) == 0o600
        with Image.open(image.path) as png:
            assert png.mode == "RGB" and png.size == (image.width, image.height)
            band = png.crop((0, 0, png.width, page_render.IMAGE_LABEL_HEIGHT))
            assert band.getpixel((2, 2)) == (255, 255, 255)
            assert band.convert("L").getextrema()[0] < 128  # the label is drawn in black
        # The page fills the reference size along its limiting axis.
        scale = min((2_048 - 46 - 1) / height, (2_048 - 1) / width)
        assert abs(image.width - width * scale) <= 1
        assert abs(image.height - page_render.IMAGE_LABEL_HEIGHT - height * scale) <= 1
        assert max(image.width, image.height) <= 2_048
    with pytest.raises(FileExistsError):
        page_render.render_page_images(original, (1,), tmp_path)


def test_a_narrow_page_image_is_widened_so_the_whole_label_shows(tmp_path):
    original = synthetic_pdf(tmp_path / "source.pdf", [(40, 400, "Synthetic narrow page"), (612, 792, "Synthetic page")])
    narrow, wide = page_render.render_page_images(original, (1, 2), tmp_path)

    def label_extent(image):
        with Image.open(image.path) as png:
            band = png.crop((0, 0, png.width, page_render.IMAGE_LABEL_HEIGHT)).convert("L")
            return band.point(lambda value: 255 if value < 128 else 0).getbbox()

    assert narrow.width > 40 * (2_048 - 46 - 1) / 400  # wider than the page alone
    assert narrow.width <= 2_048 and narrow.height <= 2_048
    narrow_box, wide_box = label_extent(narrow), label_extent(wide)
    # The label is as long on a narrow page as on a wide one (digit widths differ by a pixel or two)
    # and fits inside the canvas.
    assert abs((narrow_box[2] - narrow_box[0]) - (wide_box[2] - wide_box[0])) <= 4
    assert narrow_box[2] < narrow.width


def test_page_images_reject_more_than_five_pages_or_a_noncanonical_scope(tmp_path):
    original = synthetic_pdf(tmp_path / "source.pdf", MIXED * 2)
    with pytest.raises(page_render.PageRenderError, match="at most 5"):
        page_render.render_page_images(original, (1, 2, 3, 4, 5, 6), tmp_path)
    with pytest.raises(page_render.PageRenderError):
        page_render.render_page_images(original, (2, 1), tmp_path)
    assert not list(tmp_path.glob("*.png"))


def test_scoped_pdf_refuses_a_requested_page_that_renders_differently(tmp_path, monkeypatch):
    import pypdfium2.raw as pdfium_c

    original = synthetic_pdf(tmp_path / "source.pdf", MIXED)
    import_pages = pypdfium2.PdfDocument.import_pages

    def import_and_draw(self, *args, **kwargs):
        # Same text, but a filled rectangle changes the page's pixels.
        import_pages(self, *args, **kwargs)
        with closing(self[len(self) - 1]) as page:
            rect = pdfium_c.FPDFPageObj_CreateNewRect(10, 10, 100, 100)
            pdfium_c.FPDFPageObj_SetFillColor(rect, 0, 0, 0, 255)
            pdfium_c.FPDFPath_SetDrawMode(rect, pdfium_c.FPDF_FILLMODE_ALTERNATE, False)
            pdfium_c.FPDFPage_InsertObject(page.raw, rect)
            page.gen_content()

    monkeypatch.setattr(pypdfium2.PdfDocument, "import_pages", import_and_draw)
    with pytest.raises(page_render.PageRenderError, match="rendered image"):
        page_render.scoped_pdf(original, (2,), tmp_path / "scoped.pdf")


def test_library_versions_name_the_rendering_libraries():
    versions = page_render.library_versions()
    assert set(versions) == {"pypdfium2", "Pillow"} and all(versions.values())
