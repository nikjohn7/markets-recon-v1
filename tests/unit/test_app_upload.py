"""Dashboard: one upload of a CSV and its files, with HTML pages rendered to PDF, plans with a generated name."""
from __future__ import annotations

import csv
import io
import json
import re
import subprocess
import zipfile

from marketsrecon import batch
from marketsrecon.app import service, validation
from marketsrecon.app.storage import DataDir
from tests.app_support import make_client, page_token
from tests.summary_support import DEFAULT_SOURCES, ExtractionRunner, write_sources


def _pdf(text: str = "A synthetic web page rendered to PDF.") -> bytes:
    """A minimal one-page PDF with one line of Helvetica text."""
    stream = f"BT /F1 10 Tf 36 720 Td ({text}) Tj ET".encode("latin-1")
    objects = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        3: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> "
           b"/Contents 5 0 R >>",
        4: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        5: b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream),
    }
    body, offsets = bytearray(b"%PDF-1.4\n"), {}
    for number in sorted(objects):
        offsets[number] = len(body)
        body += b"%d 0 obj\n%s\nendobj\n" % (number, objects[number])
    xref = len(body)
    body += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % offsets[n] for n in sorted(objects))
    body += b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % xref
    return bytes(body)


def _no_views(command, prompt):
    """A fake model transport that finds no views in any document."""
    inputs = json.loads(prompt.rsplit("## Machine-readable inputs\n", 1)[1])
    assert "chunk_id" in inputs, inputs
    payload = {"summary": "Synthetic page", "candidates": []}
    return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")


def _upload_folder(tmp_path):
    """The synthetic CSV and its files, with HTML pages: one named in pdf_file, one with the Markdown file's
    name and a blank pdf_file, and one that is a row's only file."""
    manifest = write_sources(tmp_path / "upload", DEFAULT_SOURCES)
    rows = list(csv.reader(manifest.read_text(encoding="utf-8").splitlines()))
    rows[0].append("pdf_file")
    rows[1].append("pages/note-001-original.html")
    rows[2].append("")
    rows[3].append("")
    rows[3][3] = "pages/standalone-page.htm"
    rows.append(["Example Gamma Capital", "Web outlook", "https://example.test/web", "note-004.md", ""])
    folder = manifest.parent
    (folder / "markdown" / "note-004.md").write_text("\n\nA synthetic web outlook.\n", encoding="utf-8")
    pages = {"note-001-original.html": "<p>First</p>", "note-004.html": "<p>Fourth</p>",
             "standalone-page.htm": "<p>Only file</p>"}
    for name, markup in pages.items():
        (folder / name).write_text(f"<html><body>{markup}</body></html>", encoding="utf-8")
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\n").writerows(rows)
    (folder / "example-sources.csv").write_text(buffer.getvalue(), encoding="utf-8")
    manifest.unlink()
    return folder


def _files(folder):
    """Every file under the folder as (relative path, bytes), as a browser sends a dropped folder."""
    return sorted((path.relative_to(folder).as_posix(), path.read_bytes())
                  for path in folder.rglob("*") if path.is_file())


def test_one_upload_with_html_pages_and_a_zip_plans_with_a_generated_name(tmp_path, monkeypatch):
    rendered = []

    def fake_render(html_path, url, pdf_path):
        rendered.append((html_path.name, url))
        pdf_path.write_bytes(_pdf())
        return ()

    monkeypatch.setattr(validation, "render_html", fake_render)
    client, data_dir = make_client(tmp_path, ExtractionRunner(DEFAULT_SOURCES))
    folder = _upload_folder(tmp_path)
    token = page_token(client.get("/").text)
    data = DataDir(data_dir)

    # Multi-select (or a dropped folder): every file in one request, no batch name.
    uploads = [("files", (path, content, "application/octet-stream")) for path, content in _files(folder)]
    uploads.append(("files", (".DS_Store", b"\0", "application/octet-stream")))
    created = client.post("/batches", data={"csrf_token": token, "name": ""}, files=uploads, follow_redirects=False)
    assert created.status_code == 303, created.text
    bid = re.fullmatch(r"/batches/([0-9a-f]{12})/setup", created.headers["location"]).group(1)
    record = data.batch(bid)
    assert record["name"].startswith("example-sources · ") and record["name_auto"] is True
    assert sorted(name for name, _ in rendered) == ["note-001-original.html", "note-004.html", "standalone-page.htm"]
    assert ("note-001-original.html", "https://example.test/note/1") in rendered

    setup = client.get(f"/batches/{bid}/setup")
    assert setup.status_code == 200
    assert "Must fix:" not in setup.text and "Review and start" in setup.text
    records = validation.render_records(data, bid)
    assert set(records) == {"note-001-original.html", "note-004.html", "standalone-page.htm"}
    assert all(item["pdf"] and item["error"] is None and item["html_sha256"] for item in records.values())

    planned = client.post(f"/batches/{bid}/plan", data={"csrf_token": token}, follow_redirects=False)
    assert planned.status_code == 303, planned.text
    frozen = service.frozen_plan(data, bid)
    sources = {source.source: source for source in frozen.manifest.sources}
    assert sources["Research note 001"].pdf_file.path.name == "note-001-original.html.pdf"
    assert sources["Web outlook"].pdf_file.path.name == "note-004.html.pdf"
    assert sources["Research note 002"].pdf_file is None
    only = sources["Research note 003"]
    assert only.pdf_only and only.pdf_file is None and only.local_file.path.name == "standalone-page.htm.pdf"
    assert only.engine_source().source_type == "pdf"
    uploaded = (data.intake_dir(bid) / validation.UPLOADED_CSV).read_text(encoding="utf-8")
    assert "pages/note-001-original.html" in uploaded

    # A zip of the same folder, inside another folder and with system files: folders are ignored.
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        for path, content in _files(folder):
            bundle.writestr(f"export/research/{path}", content)
        bundle.writestr("__MACOSX/export/._note-001.md", b"\0")
        bundle.writestr("export/notes.docx", b"not used")
    rendered.clear()
    zipped = client.post("/batches", data={"csrf_token": token},
                         files=[("files", ("example-sources.zip", archive.getvalue(), "application/zip"))],
                         follow_redirects=False)
    assert zipped.status_code == 303, zipped.text
    zid = re.fullmatch(r"/batches/([0-9a-f]{12})/setup", zipped.headers["location"]).group(1)
    assert data.batch(zid)["name"].startswith("example-sources · ")
    assert data.batch(zid)["skipped_files"] == ["notes.docx"]
    assert len(rendered) == 3
    assert client.post(f"/batches/{zid}/plan", data={"csrf_token": token}, follow_redirects=False).status_code == 303
    assert len(service.frozen_plan(data, zid).manifest.sources) == len(DEFAULT_SOURCES) + 1

    # An HTML page named in the CSV but not uploaded is reported on its row in plain words.
    missing = [item for item in _files(folder) if item[0] != "note-001-original.html"]
    partial = client.post("/batches", data={"csrf_token": token, "name": "Partial upload"},
                          files=[("files", (path, content, "application/octet-stream")) for path, content in missing],
                          follow_redirects=False)
    pid = re.fullmatch(r"/batches/([0-9a-f]{12})/setup", partial.headers["location"]).group(1)
    assert data.batch(pid)["name"] == "Partial upload"
    page = client.get(f"/batches/{pid}/setup").text
    assert "Row 2: the HTML file named in the CSV wasn&#39;t uploaded:" in page

    # A row whose only file is an HTML page is processed as a PDF source through to published results.
    only = tmp_path / "only"
    only.mkdir()
    (only / "page.html").write_text("<html><body><p>A synthetic web page.</p></body></html>", encoding="utf-8")
    (only / "sources.csv").write_text("firm,source,url,local_file\nExample Delta Research,Web page,"
                                      "https://example.test/page,page.html\n", encoding="utf-8")
    single = client.post("/batches", data={"csrf_token": token}, files=[
        ("files", (path.name, path.read_bytes(), "application/octet-stream")) for path in sorted(only.iterdir())
    ], follow_redirects=False)
    sid = re.fullmatch(r"/batches/([0-9a-f]{12})/setup", single.headers["location"]).group(1)
    assert client.post(f"/batches/{sid}/plan", data={"csrf_token": token}, follow_redirects=False).status_code == 303
    frozen = service.frozen_plan(data, sid)
    approval = service.write_batch_approval(data, sid, frozen.sha256, frozen.proposed_call_limit)
    status = batch.start(data.job_dir(sid), batch.BatchAuthorization.load(approval), runner=_no_views, workers=1)
    assert status.state.outputs_ready and status.state.status == "completed", status.state
    [source] = frozen.manifest.sources
    assert source.pdf_only and [item.status for item in status.sources] == ["completed"]
