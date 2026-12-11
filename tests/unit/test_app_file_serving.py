"""Page and document serving is limited to the batch's frozen inputs.

Synthetic data only: two invented Markdown notes, one paired with a small
two-page PDF written here, run to finished outputs with the fake extraction
runner. No network and no model calls.
"""
from __future__ import annotations

import csv
import os
import re

from marketsrecon import batch
from marketsrecon.app import results_view, service
from marketsrecon.app.storage import DataDir
from tests.app_support import make_client
from tests.results_support import synthetic_results
from tests.summary_support import ExtractionRunner, SyntheticSource

SCRIPT = "<script>alert('synthetic')</script>"


def _pdf(lines: list[str]) -> bytes:
    """A minimal PDF with one line of Helvetica text per page."""
    objects = {1: b"<< /Type /Catalog /Pages 2 0 R >>", 3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"}
    kids = []
    for index, text in enumerate(lines):
        page_id, content_id = 4 + 2 * index, 5 + 2 * index
        stream = f"BT /F1 10 Tf 36 720 Td ({text}) Tj ET".encode("latin-1")
        objects[content_id] = b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream)
        objects[page_id] = (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>").encode()
        kids.append(f"{page_id} 0 R")
    objects[2] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(lines)} >>".encode()
    body, offsets = bytearray(b"%PDF-1.4\n"), {}
    for number in sorted(objects):
        offsets[number] = len(body)
        body += b"%d 0 obj\n%s\nendobj\n" % (number, objects[number])
    xref = len(body)
    body += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    body += b"".join(b"%010d 00000 n \n" % offsets[number] for number in sorted(objects))
    body += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(body)


def _seed(data_dir) -> tuple[str, SyntheticSource, SyntheticSource]:
    """A finished batch whose first note has a PDF and whose second is Markdown only."""
    paired, markdown_only = SyntheticSource(1, "Example Alpha Partners"), SyntheticSource(2, "Example Beta Advisers")
    data = DataDir(data_dir)
    bid = data.create_batch("Synthetic file serving", outputs="results_only")
    intake = data.intake_dir(bid)
    (intake / "markdown").mkdir()
    (intake / "pdf").mkdir()
    (intake / "pdf" / "note-001.pdf").write_bytes(_pdf(["Synthetic contents page", paired.quote]))
    with (intake / "sources.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(("firm", "source", "url", "local_file", "pdf_file"))
        for source, pdf in ((paired, "pdf/note-001.pdf"), (markdown_only, "")):
            name = f"markdown/note-{source.number:03}.md"
            (intake / name).write_text(f"\n\n{source.quote}\n\n{SCRIPT}\n", encoding="utf-8")
            writer.writerow((source.firm, source.title, source.url, name, pdf))
    frozen = service.plan_batch(data, bid)
    approval = service.write_batch_approval(data, bid, frozen.sha256, frozen.proposed_call_limit)
    runner = ExtractionRunner((paired, markdown_only))
    status = batch.start(data.job_dir(bid), batch.BatchAuthorization.load(approval), runner=runner, workers=1)
    assert status.state.outputs_ready, status.state
    return bid, paired, markdown_only


def test_pages_and_documents_are_served_only_from_verified_frozen_inputs(tmp_path):
    client, data_dir = make_client(tmp_path, runner=None)
    bid, paired, markdown_only = _seed(data_dir)
    data = DataDir(data_dir)
    base = f"/batches/{bid}/sources"

    document = client.get(f"{base}/{markdown_only.source_id}/document")
    assert document.status_code == 200
    assert markdown_only.quote in document.text
    assert "&lt;script&gt;alert(" in document.text and SCRIPT not in document.text

    page = client.get(f"{base}/{paired.source_id}/pages/2.png")
    assert page.status_code == 200
    assert page.headers["content-type"] == "image/png"
    assert page.headers["x-content-type-options"] == "nosniff"
    assert page.content.startswith(b"\x89PNG\r\n\x1a\n")
    cached = [path for path in data.cache_dir(bid).rglob("*") if path.is_file()]
    assert cached and all(re.fullmatch(r"[0-9a-f]{64}\.pdf|physical-page-\d{4}\.png", path.name) for path in cached)

    # Unknown sources, traversal, bad pages and files outside the frozen manifest are not found.
    (data.intake_dir(bid) / "markdown" / "extra-note.md").write_text("Synthetic stray note.\n", encoding="utf-8")
    refused = [
        f"{base}/no-such-source/document",
        f"{base}/extra-note/document",
        f"{base}/registry/document",
        f"{base}/sources/document",
        f"{base}/..%2F..%2Fetc/document",
        f"{base}/..%2F..%2Fregistry.json/pages/1.png",
        f"{base}/../../etc/document",
        f"{base}/%2E%2E/document",
        f"{base}/{paired.source_id}/pages/0.png",
        f"{base}/{paired.source_id}/pages/3.png",
        f"{base}/{paired.source_id}/pages/abc.png",
        f"{base}/{paired.source_id}/pages/1.5.png",
        f"{base}/{paired.source_id}/pages/-1.png",
        f"{base}/{markdown_only.source_id}/pages/1.png",
        f"/batches/not-a-batch/sources/{paired.source_id}/document",
        f"/batches/ABCDEF012345/sources/{paired.source_id}/pages/1.png",
        f"/batches/000000000000/sources/{paired.source_id}/document",
    ]
    for url in refused:
        response = client.get(url)
        assert response.status_code == 404, (url, response.status_code)

    # A frozen input changed after the plan is refused, even with a cached page image.
    pdf = data.intake_dir(bid) / "pdf" / "note-001.pdf"
    os.chmod(pdf, 0o600)
    pdf.write_bytes(_pdf(["Synthetic replaced page", "Another synthetic page"]))
    assert client.get(f"{base}/{paired.source_id}/pages/2.png").status_code == 409
    note = data.intake_dir(bid) / "markdown" / f"note-{markdown_only.number:03}.md"
    os.chmod(note, 0o600)
    note.write_text("Synthetic replacement text.\n", encoding="utf-8")
    changed = client.get(f"{base}/{markdown_only.source_id}/document")
    assert changed.status_code == 409
    assert "Synthetic replacement text." not in changed.text


def test_evidence_links_require_verified_physical_pages():
    index = results_view.ResultsIndex(synthetic_results())
    links = {doc.source_id: results_view.SourceLink(doc.source_id, bool(doc.pdf_sha256))
             for doc in index.documents.values()}
    unverified = next(p for p in index.passages.values() if p.page_outcome == "not_found" and p.locator.pages)
    link = results_view.page_link("batch", index, links, unverified)
    assert link.kind == "document"
    assert link.href.endswith(f"/document?passage={unverified.passage_id}")

    for basis in ("whole_page", "columns", "pdf_read"):
        passage = next(p for p in index.passages.values() if p.match_basis == basis)
        link = results_view.page_link("batch", index, links, passage)
        assert link.kind == "page"
        assert link.href.endswith(f"/pages/{passage.locator.pages[0]}.png")
