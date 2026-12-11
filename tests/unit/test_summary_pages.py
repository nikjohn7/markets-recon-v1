"""Firm pages and the verified Word binder over a completed synthetic batch, through the batch service."""

import itertools
import json
import re
import shutil
from dataclasses import replace

import pytest
from docx import Document

from marketsrecon import batch, llm
from marketsrecon import results as rc
from marketsrecon.batch_dispatch import read_calls
from marketsrecon.batch_plan import BatchError
from marketsrecon.batch_store import JobStore
from marketsrecon.summary_digests import verify_digests
from marketsrecon.summary_pages import run_binder_stage, verify_firm_pages
from marketsrecon.summary_store import (
    SummaryStore,
    binder_receipt_path,
    firm_page_receipt_path,
    read_completed_batch,
    verify_batch_binding,
)
from tests.summary_support import (
    RICH_FIRMS,
    RICH_INCLUDED_IDS,
    RICH_SOURCES,
    SummaryRunner,
    batch_snapshot,
    complete_batch,
    interrupt_binder,
    summary_authorization,
)


_SUMMARY_IDS = itertools.count(1)
_TITLE = "Example outlook binder"
_PAGES = tuple(page for _, page in RICH_FIRMS)
_FIRM_URLS = {
    firm: [source.url for source in RICH_SOURCES if source.firm == firm and not source.invalid]
    for firm, _ in RICH_FIRMS
}


@pytest.fixture(autouse=True)
def _disable_live_transport(monkeypatch):
    def reject(*args):
        pytest.fail("unexpected attempt to dispatch without the injected runner")

    monkeypatch.setattr(llm, "_default_runner", reject)


@pytest.fixture(scope="module")
def completed(tmp_path_factory):
    return complete_batch(tmp_path_factory.mktemp("summary-pages"), RICH_SOURCES)


def _plan(completed, stages=("digests", "firm_pages", "binder")):
    title = _TITLE if "binder" in stages else None
    return batch.plan_summary(completed.job_dir, f"pages-{next(_SUMMARY_IDS)}", stages=stages, title=title)


def _start(completed, plan, runner):
    return batch.start_summary(
        completed.job_dir, plan.summary_id, summary_authorization(plan), runner=runner, workers=1,
    )


def _resume(completed, plan, runner):
    return batch.resume_summary(
        completed.job_dir, plan.summary_id, summary_authorization(plan), runner=runner, workers=1,
    )


def _summary_root(completed, plan):
    return completed.job_dir / "summaries" / plan.summary_id


def _attempts(status, stage, key=None):
    return [attempt for attempt in status.attempts
            if attempt.stage == stage and (key is None or attempt.unit_id == key)]


def _expected_calls():
    return [("digest", source_id) for source_id in RICH_INCLUDED_IDS] + [("firm_page", firm) for firm, _ in RICH_FIRMS]


def _sources_section(text):
    return text[re.search(r"(?im)^##\s+sources\b", text).start():]


def _docx_text(path):
    return "\n".join(paragraph.text for paragraph in Document(str(path)).paragraphs)


def _docx_links(path):
    part = Document(str(path)).part
    return [rel.target_ref for rel in part.rels.values() if rel.reltype.endswith("/hyperlink")]


def test_full_summary_run_writes_firm_pages_and_a_verified_binder(completed):
    before = batch_snapshot(completed.job_dir)
    ledger = read_calls(JobStore(completed.job_dir), recover_outcomes=False)
    extraction_calls = list(completed.runner.calls)
    plan = _plan(completed)
    runner = SummaryRunner()

    status = _start(completed, plan, runner)

    assert runner.calls == _expected_calls()
    assert completed.runner.calls == extraction_calls
    assert read_calls(JobStore(completed.job_dir), recover_outcomes=False) == ledger
    assert batch_snapshot(completed.job_dir) == before
    verified_batch = read_completed_batch(JobStore(completed.job_dir))
    assert set(verified_batch.units) == {unit.unit_id for unit in completed.plan.units}
    batch_status = batch.status(completed.job_dir)
    assert batch_status.state.outputs_ready and "reconcile" in batch_status.completed_outputs

    assert status.state.status == "completed" and status.state.outputs_ready
    assert status.binding_error is None
    assert status.completed_stages == ("digests", "firm_pages", "binder")
    assert [(stage.stage, stage.status, stage.completed, stage.expected) for stage in status.stages] == [
        ("digests", "completed", 5, 5), ("firm_pages", "completed", 3, 3), ("binder", "completed", 1, 1),
    ]
    assert status.calls_used == len(RICH_INCLUDED_IDS) + len(RICH_FIRMS)
    version = plan.batch.results_content_sha256
    for path in status.outputs["digests"]:
        assert json.loads(path.read_text(encoding="utf-8"))["results_content_sha256"] == version

    root = _summary_root(completed, plan)
    pages = status.outputs["firm_pages"]
    assert len(pages) == len(RICH_FIRMS)
    for (firm, page), path in zip(RICH_FIRMS, pages, strict=True):
        [attempt] = _attempts(status, "firm_page", page)
        attempt_root = root / "work/firm-pages" / page / attempt.attempt_id
        assert path == attempt_root / "output" / f"{page}.md"
        assert {entry.name for entry in (attempt_root / "output").iterdir()} == {
            f"{page}.md", f"{page}.results.json", "provenance",
        }
        assert (attempt_root / "output/provenance/firm_page.md").is_file()
        assert sorted(entry.name for entry in (attempt_root / "digests").iterdir()) == sorted(
            f"{source_id}.json" for source_id in RICH_INCLUDED_IDS
        )
        sidecar = json.loads((attempt_root / "output" / f"{page}.results.json").read_text(encoding="utf-8"))
        assert sidecar["results_content_sha256"] == version
        text = path.read_text(encoding="utf-8")
        assert text.startswith(f"# {firm}\n")
        for url in _FIRM_URLS[firm]:
            assert f"({url})" in _sources_section(text)
        assert ("## Unresolved allocation calls" in text) == (firm == "Example Gamma Capital")
        details = JobStore(root).read_record(firm_page_receipt_path(page))["details"]
        assert (details["page"], details["results_content_sha256"]) == (page, version)
        assert [source_id for source_id, _ in details["digest_receipts"]] == list(RICH_INCLUDED_IDS)

    [binder] = status.outputs["binder"]
    [binder_attempt] = _attempts(status, "binder")
    binder_root = root / "work/binder" / binder_attempt.attempt_id
    assert binder == binder_root / "output/binder.docx"
    assert (binder_root / "output/provenance/bind.md").is_file()
    assert sorted(entry.name for entry in (binder_root / "pages").iterdir()) == [f"{page}.md" for page in _PAGES]
    receipt = JobStore(root).read_record(binder_receipt_path())
    assert receipt["details"]["results_content_sha256"] == version
    assert [page for page, _ in receipt["details"]["firm_page_receipts"]] == list(_PAGES)

    text = _docx_text(binder)
    assert text.startswith(_TITLE)
    positions = [text.index(firm) for firm, _ in RICH_FIRMS]
    assert positions == sorted(positions)
    assert "Unresolved allocation calls" in text
    assert sorted(_docx_links(binder)) == sorted(url for urls in _FIRM_URLS.values() for url in urls)

    again = batch.summary_status(completed.job_dir, plan.summary_id)
    assert again.state.outputs_ready and again.outputs == status.outputs


def test_digests_and_firm_pages_without_the_binder(completed):
    plan = _plan(completed, ("digests", "firm_pages"))
    runner = SummaryRunner()

    status = _start(completed, plan, runner)

    assert runner.calls == _expected_calls()
    assert status.state.outputs_ready and status.completed_stages == ("digests", "firm_pages")
    assert set(status.outputs) == {"digests", "firm_pages"}
    assert _attempts(status, "binder") == []
    root = _summary_root(completed, plan)
    assert not (root / binder_receipt_path()).exists() and not (root / "work/binder").exists()


def test_interrupted_firm_page_resumes_only_unfinished_pages(completed):
    plan = _plan(completed)
    interrupted_firm, interrupted_page = RICH_FIRMS[1]
    runner = SummaryRunner(interrupt_at=("firm_page", interrupted_firm))

    with pytest.raises(KeyboardInterrupt):
        _start(completed, plan, runner)

    assert runner.calls == _expected_calls()[:len(RICH_INCLUDED_IDS) + 2]
    status = batch.summary_status(completed.job_dir, plan.summary_id)
    assert status.state.status == "interrupted" and not status.state.outputs_ready
    assert [(stage.status, stage.completed) for stage in status.stages] == [
        ("completed", 5), ("interrupted", 1), ("queued", 0),
    ]
    finished = {attempt.attempt_id for attempt in status.attempts if attempt.status == "completed"}
    [earlier] = _attempts(status, "firm_page", interrupted_page)
    assert earlier.status == "interrupted"

    resumed_runner = SummaryRunner()
    resumed = _resume(completed, plan, resumed_runner)

    assert resumed_runner.calls == [("firm_page", firm) for firm, _ in RICH_FIRMS[1:]]
    assert resumed.state.outputs_ready
    assert finished <= {attempt.attempt_id for attempt in resumed.attempts if attempt.status == "completed"}
    attempts = _attempts(resumed, "firm_page", interrupted_page)
    assert [attempt.status for attempt in attempts] == ["interrupted", "completed"]
    assert attempts[0] == earlier
    assert (_summary_root(completed, plan) / "work/firm-pages" / interrupted_page / earlier.attempt_id).is_dir()
    assert len(_attempts(resumed, "digest")) == len(RICH_INCLUDED_IDS)


def _stop_at_binder(completed, plan):
    with interrupt_binder() as calls, pytest.raises(KeyboardInterrupt):
        _start(completed, plan, SummaryRunner())
    assert calls == [1]
    status = batch.summary_status(completed.job_dir, plan.summary_id)
    assert status.completed_stages == ("digests", "firm_pages")
    assert [attempt.status for attempt in _attempts(status, "binder")] == ["interrupted"]
    return status


def _assert_binder_withheld(completed, plan, *, status_match=None):
    runner = SummaryRunner()
    with pytest.raises(BatchError):
        _resume(completed, plan, runner)
    assert runner.calls == []
    root = _summary_root(completed, plan)
    assert not (root / binder_receipt_path()).exists()
    assert all(attempt.status != "completed" for attempt in SummaryStore(completed.job_dir, plan.summary_id).attempts()
               if attempt.stage == "binder")
    state = SummaryStore(completed.job_dir, plan.summary_id).read_state()
    assert not state.outputs_ready and state.status != "completed"
    if status_match is None:
        status = batch.summary_status(completed.job_dir, plan.summary_id)
        assert status.binding_error is not None and "stale" in status.binding_error
        assert not status.state.outputs_ready and status.outputs == {}
        assert "binder" not in status.completed_stages
    else:
        with pytest.raises(BatchError, match=status_match):
            batch.summary_status(completed.job_dir, plan.summary_id)


def test_invalid_results_edit_with_the_same_content_hash_withholds_the_binder(tmp_path):
    completed = complete_batch(tmp_path, RICH_SOURCES)
    plan = _plan(completed)
    _stop_at_binder(completed, plan)
    path = completed.job_dir / "reconciled/results.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["documents"][0]["title"] = "Altered research note"
    assert payload["content_sha256"] == plan.batch.results_content_sha256
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(ValueError):
        rc.load_results(path.read_text(encoding="utf-8"))

    _assert_binder_withheld(completed, plan)


def test_valid_results_with_a_new_content_version_withholds_the_binder(tmp_path):
    completed = complete_batch(tmp_path, RICH_SOURCES)
    plan = _plan(completed)
    _stop_at_binder(completed, plan)
    path = completed.job_dir / "reconciled/results.json"
    data = rc.load_results(path.read_text(encoding="utf-8"))
    failure = data.failures[0]
    changed = replace(data, failures=(replace(failure, message=f"{failure.message} Revised."), *data.failures[1:]))
    changed = replace(changed, content_sha256=rc.content_sha256(changed))
    path.write_text(rc.dumps(changed), encoding="utf-8")
    assert rc.load_results(path.read_text(encoding="utf-8")).content_sha256 != plan.batch.results_content_sha256

    _assert_binder_withheld(completed, plan)


def test_changed_firm_page_withholds_the_binder(completed):
    plan = _plan(completed)
    status = _stop_at_binder(completed, plan)
    page = status.outputs["firm_pages"][0]
    page.write_text(page.read_text(encoding="utf-8") + "\nAn added invented sentence.\n", encoding="utf-8")

    _assert_binder_withheld(completed, plan, status_match="does not match its receipt")


def test_missing_firm_page_and_receipt_withhold_the_binder(completed):
    plan = _plan(completed)
    status = _stop_at_binder(completed, plan)
    page = _PAGES[2]
    status.outputs["firm_pages"][2].unlink()
    (_summary_root(completed, plan) / firm_page_receipt_path(page)).unlink()

    _assert_binder_withheld(completed, plan, status_match="Missing firm page receipt")


def test_extra_markdown_pages_never_reach_the_binder(completed):
    plan = _plan(completed)
    status = _stop_at_binder(completed, plan)
    root = _summary_root(completed, plan)
    [stale] = _attempts(status, "binder")
    extra = "# Example Extra Firm\n\nThis invented page must stay out of the binder.\n\n## Sources\n"
    leaks = (
        root / "work/binder" / stale.attempt_id / "pages" / "example-extra-firm.md",
        root / "work/binder" / "example-extra-firm.md",
        root / "work/firm-pages" / "example-extra-firm.md",
        root / "work/firm-pages" / _PAGES[0] / "example-extra-firm.md",
    )
    for path in leaks:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(extra, encoding="utf-8")

    runner = SummaryRunner()
    resumed = _resume(completed, plan, runner)

    assert runner.calls == []
    assert resumed.state.outputs_ready
    [binder] = resumed.outputs["binder"]
    current = binder.parent.parent
    assert current.name != stale.attempt_id
    assert sorted(entry.name for entry in (current / "pages").iterdir()) == [f"{page}.md" for page in _PAGES]
    for page, path in zip(_PAGES, resumed.outputs["firm_pages"], strict=True):
        assert (current / "pages" / f"{page}.md").read_bytes() == path.read_bytes()
    text = _docx_text(binder)
    assert "Example Extra Firm" not in text and "must stay out" not in text
    assert all(path.is_file() for path in leaks)


def test_binder_stage_refuses_an_incomplete_page_set(completed):
    plan = _plan(completed)
    _stop_at_binder(completed, plan)
    store = SummaryStore(completed.job_dir, plan.summary_id)

    with store.writer() as writer:
        frozen = writer.read_plan()
        verified_batch = verify_batch_binding(completed.job_dir, frozen)
        digests = verify_digests(writer, frozen, verified_batch)
        pages = verify_firm_pages(writer, frozen, digests)
        assert tuple(pages) == _PAGES
        before = writer.attempts()
        for incomplete in ({key: pages[key] for key in _PAGES[:-1]}, {}, None):
            with pytest.raises(BatchError, match="every expected firm page"):
                run_binder_stage(writer, frozen, verified_batch, incomplete)
        reordered = {key: pages[key] for key in reversed(_PAGES)}
        with pytest.raises(BatchError, match="every expected firm page"):
            run_binder_stage(writer, frozen, verified_batch, reordered)
        assert writer.attempts() == before
    assert not (store.root / binder_receipt_path()).exists()


def _completed_summary(completed):
    plan = _plan(completed)
    status = _start(completed, plan, SummaryRunner())
    assert status.state.outputs_ready
    return plan, status


def _assert_rejected(completed, plan, match):
    with pytest.raises(BatchError, match=match):
        batch.summary_status(completed.job_dir, plan.summary_id)
    runner = SummaryRunner()
    with pytest.raises(BatchError, match=match):
        _resume(completed, plan, runner)
    assert runner.calls == []


def test_tampered_binder_fails_explicitly(completed):
    plan, status = _completed_summary(completed)
    [binder] = status.outputs["binder"]
    binder.write_bytes(binder.read_bytes() + b"\0")

    _assert_rejected(completed, plan, "does not match its receipt")


def test_tampered_binder_receipt_fails_explicitly(completed):
    plan, _ = _completed_summary(completed)
    path = _summary_root(completed, plan) / binder_receipt_path()
    path.write_text(path.read_text(encoding="utf-8").replace('"binder"', '"firm_page"', 1), encoding="utf-8")

    _assert_rejected(completed, plan, "checksum or format is invalid: checkpoints/binder.json")


def test_removed_binder_receipt_after_completed_attempt_fails(completed):
    plan, _ = _completed_summary(completed)
    (_summary_root(completed, plan) / binder_receipt_path()).unlink()

    _assert_rejected(completed, plan, "Missing binder receipt for a completed binder attempt")


def test_firm_page_receipt_for_an_unplanned_page_fails(completed):
    plan, _ = _completed_summary(completed)
    root = _summary_root(completed, plan)
    shutil.copyfile(root / firm_page_receipt_path(_PAGES[0]), root / firm_page_receipt_path("example-unplanned-firm"))

    _assert_rejected(completed, plan, "page outside the summary plan")
