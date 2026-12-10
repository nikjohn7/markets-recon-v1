"""Qualifier page checks stop the unit on a refused or out-of-scope request."""

import json
import subprocess
from collections import namedtuple
from pathlib import Path
from types import SimpleNamespace

import pypdfium2
import pytest

from marketsrecon import batch, ingest, llm, pdfinventory, run
from marketsrecon.batch_plan import BatchError
from marketsrecon.recording import RecordingContext, RecordingError


STANCE = "We are overweight US equities in the illustrative portfolio."
QUALIFIER = "Limit the position to listed instruments."
LEAF = "US Large Cap"
# A hashable stand-in for the pending qualifier fields a page check reads.
_Pending = namedtuple("_Pending", "candidate_cited_pages quote")


def _paired_inputs(root):
    (root / "markdown").mkdir(parents=True)
    note = root / "markdown/note.md"
    note.write_text(STANCE + "\n", encoding="utf-8")
    pdf = root / "note.pdf"
    with pypdfium2.PdfDocument.new() as document:
        for _ in range(2):
            document.new_page(612, 792).close()
        document.save(pdf)
    manifest = root / "sources.csv"
    manifest.write_text(
        "firm,source,url,local_file,pdf_file\n"
        "Synthetic Firm,Research note,https://example.test/note,markdown/note.md,note.pdf\n",
        encoding="utf-8",
    )
    return manifest


class _Runner:
    """Answer analysis, checker and qualifier page checks; record each stage."""

    def __init__(self, *, stance=True):
        self.stance = stance
        self.calls = []

    def __call__(self, command, prompt):
        inputs = json.loads(prompt.rsplit("## Machine-readable inputs\n", 1)[1])
        if "quotes" in inputs:
            self.calls.append(("qualifier_page", inputs["physical_page"]))
            payload = {"judgments": [{"quote_id": item["quote_id"], "judgment": "present_verbatim"}
                                     for item in inputs["quotes"]]}
        elif "chunk_id" in inputs:
            self.calls.append(("analyze", inputs["chunk_id"]))
            candidates, later = [], []
            if inputs["chunk_id"].startswith("pdf:"):
                later = [{"sub_asset_class": LEAF, "view": "O",
                          "qualifiers": [{"kind": "sizing", "quote": QUALIFIER}]}]
            elif self.stance:
                candidates = [{
                    "source_id": inputs["source_id"], "chunk_id": inputs["chunk_id"], "view": "O",
                    "sub_asset_raw": LEAF, "sub_asset_class": LEAF, "taxonomy_match": "exact",
                    "call_language": "explicit_stance", "evidence_kind": "prose", "evidence_quote": STANCE,
                    "locator": inputs["chunk_id"], "reasoning": "The note states its allocation.",
                }]
            payload = {"summary": "Synthetic update", "candidates": candidates, "qualifier_only": later}
        else:
            self.calls.append(("check", None))
            payload = {"verdicts": [{
                "index": candidate["index"], "supports_view": "pass", "forward_looking": "pass",
                "asset_match": "pass", "evidence_strength": "decisive",
            } for candidate in inputs["candidates"]]}
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")


@pytest.fixture
def _synthetic_pdf(monkeypatch):
    # The PDF's text layer lacks the qualifier, so only a page check can verify it.
    monkeypatch.setattr(llm, "_default_runner", lambda *args: pytest.fail("unexpected live dispatch"))
    monkeypatch.setattr(run, "_pdf_page_texts", lambda _: ["", ""])
    monkeypatch.setattr(ingest, "_extract_pdf_text", lambda *args, **kwargs: ("\n\n", 2, (), (), ""))
    monkeypatch.setattr(pdfinventory, "inventory_selection",
                        lambda *args: SimpleNamespace(selected_pages=(2,), shadow_addition_pages=()))


def test_call_limit_on_a_qualifier_page_check_stops_the_unit_and_resume_completes(
    tmp_path, monkeypatch, _synthetic_pdf,
):
    manifest = _paired_inputs(tmp_path / "submission")
    job = tmp_path / "job"
    monkeypatch.chdir(tmp_path)
    frozen = batch.plan(manifest, job, outputs=("reconcile",))
    # No stance candidate, so no checker call follows: only the page check's
    # reservation can exceed the limit, and the unit must not seal without it.
    runner = _Runner(stance=False)

    limited = batch.BatchAuthorization(frozen.job_id, frozen.sha256, 2)
    with pytest.raises(BatchError, match="call limit exhausted"):
        batch.start(job, limited, runner=runner, workers=1)
    assert [stage for stage, _ in runner.calls] == ["analyze", "analyze"]
    stopped = batch.status(job)
    assert stopped.state.status == "failed" and not stopped.state.outputs_ready
    assert [(attempt.stage, attempt.status) for attempt in stopped.attempts] == [("unit", "failed")]
    assert "call limit exhausted" in stopped.attempts[0].error
    assert not list(job.glob("checkpoints/units/*.json"))

    renewed = batch.BatchAuthorization(frozen.job_id, frozen.sha256, frozen.proposed_call_limit)
    ready = batch.resume(job, renewed, runner=runner, workers=1)
    assert ready.state.status == "completed" and ready.state.outputs_ready
    assert [(attempt.stage, attempt.status) for attempt in ready.attempts] == [
        ("unit", "failed"), ("unit", "completed"), ("reconcile", "completed"),
    ]
    assert [stage for stage, _ in runner.calls[2:]] == ["analyze", "analyze", "qualifier_page"]
    assert ready.calls_used == 5


def _verifier(tmp_path, scope, runner):
    context = RecordingContext("synthetic", tmp_path / "records", "run")
    return run._make_qualifier_page_verifier(
        "synthetic-note", engine="claude", model="claude-haiku-5-5", effort="high",
        runner=runner, context=context, stats={}, scope=scope,
    )


@pytest.mark.parametrize("selected, chunks, problem", [
    ({1}, ({1, 2},), "outside the source's selected pages"),
    ({1, 2}, ({1},), "outside every analyzed chunk's pages"),
])
def test_qualifier_page_check_outside_the_analyzed_scope_stops_the_unit(tmp_path, selected, chunks, problem):
    pdf = tmp_path / "note.pdf"
    pdf.write_bytes(b"%PDF synthetic fake runner input")
    scope = run._QualifierPageScope(pdf, frozenset(selected), tuple(frozenset(pages) for pages in chunks))
    verify = _verifier(tmp_path, scope, lambda *args: pytest.fail("an out-of-scope page must not be sent"))
    pending = [run._PendingPdfQualifier(_Pending((), QUALIFIER), pdf, (2,))]
    with pytest.raises(run.QualifierScopeError, match=problem):
        run._verify_pdf_qualifiers(pending, verify)
    with pytest.raises(run.QualifierScopeError, match="other than the source's analyzed PDF"):
        _verifier(tmp_path, scope, None)(tmp_path / "other.pdf", 1, (QUALIFIER,))


def test_only_a_plain_recording_failure_ends_the_optional_page_checks(tmp_path):
    pdf = tmp_path / "note.pdf"
    pending = [run._PendingPdfQualifier(_Pending((), QUALIFIER), pdf, (1, 2))]
    attempted = []

    def failing(error):
        def verify(path, page, quotes):
            attempted.append(page)
            raise error
        return verify

    assert run._verify_pdf_qualifiers(pending, failing(RecordingError("synthetic write failure"))) == {}
    assert attempted == [1]

    class Stop(RecordingError):
        pass

    with pytest.raises(Stop):
        run._verify_pdf_qualifiers(pending, failing(Stop("synthetic stop")))


def _blank_pdf(path, pages):
    with pypdfium2.PdfDocument.new() as document:
        for _ in range(pages):
            document.new_page(612, 792).close()
        document.save(path)
    return path


@pytest.mark.parametrize("kind", ["pdf", "printed_html", "paired"])
def test_every_pdf_read_source_records_its_page_count_and_scopes_its_pages(tmp_path, monkeypatch, kind):
    """Ingest always counts a PDF it reads by pages, so the qualifier scope never collapses to no pages."""
    monkeypatch.setattr(ingest, "_ocr_pdf_pages", lambda path, pages, runner=None: ({}, "OCR not run"))
    pdf = _blank_pdf(tmp_path / "input.pdf", 3)
    common = {"source_id": "synthetic-note", "firm": "Synthetic Firm", "date": "", "source": "Research note",
              "url": "https://example.test/note", "resolved_url": "https://example.test/note"}
    printer = None
    if kind == "pdf":
        source = ingest.SourceRecord(**common, source_type="pdf", local_path=pdf)
    elif kind == "printed_html":
        monkeypatch.setattr(ingest, "_fetch_html", lambda *args, **kwargs: "<html>" + '<img src="c.png">' * 6 + "</html>")
        source = ingest.SourceRecord(**common, source_type="html")
        printer = lambda url, output: output.write_bytes(pdf.read_bytes())
    else:
        note = tmp_path / "note.md"
        note.write_text(STANCE + "\n", encoding="utf-8")
        monkeypatch.setattr(pdfinventory, "inventory_selection",
                            lambda *args: SimpleNamespace(selected_pages=(2,), shadow_addition_pages=()))
        source = ingest.SourceRecord(**common, source_type="md", local_path=note, pdf_path=pdf)

    ingested = ingest.create_snapshot(source, tmp_path / "work", printer=printer)
    scope = run._qualifier_page_scope(ingested)

    if kind == "paired":
        assert ingested.pdf_page_count == 3 and scope.pdf_path == ingested.pdf_native_path
        assert scope.selected_pages == frozenset({2})
    else:
        assert ingested.printed_pdf is (kind == "printed_html")
        assert ingested.page_count == 3 and scope.pdf_path == ingested.native_source_path
        assert scope.selected_pages == frozenset({1, 2, 3})
    for page in scope.selected_pages:
        scope.require(scope.pdf_path, page)
