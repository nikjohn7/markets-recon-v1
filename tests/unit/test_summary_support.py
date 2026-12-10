"""Sanity checks for the synthetic batches and fake summary transport used by summary tests."""

import json
import subprocess
from collections import Counter

import pytest
from docx import Document

from marketsrecon import batch, llm, summarize
from marketsrecon import results as rc
from marketsrecon.recording import RecordingContext
from marketsrecon.summary_dispatch import SummaryAuthorization
from marketsrecon.summary_store import verify_batch_binding, verify_source_run
from tests.summary_support import (
    RICH_COMPANION_IDS, RICH_CONFLICT_IDS, RICH_FAILED_IDS, RICH_FIRMS, RICH_INCLUDED_IDS, RICH_NO_CALL_ID,
    RICH_SOURCES, SummaryRunner, batch_snapshot, complete_batch, interrupt_binder, summary_authorization,
    write_summary_authorization,
)


def _reject(*args):
    pytest.fail("unexpected attempt to dispatch without the injected runner")


@pytest.fixture(autouse=True)
def _disable_live_transport(monkeypatch):
    monkeypatch.setattr(llm, "_default_runner", _reject)


@pytest.fixture(scope="module")
def rich(tmp_path_factory):
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(llm, "_default_runner", _reject)
        return complete_batch(tmp_path_factory.mktemp("rich"), RICH_SOURCES)


def _firm_page(firm, sources, runner, tmp_path):
    context = RecordingContext("support", tmp_path / "records", "firm_page")
    return summarize.write_firm_page(
        firm, [], [], sources, engine=summarize.FIRMPAGE_ENGINE, model=summarize.FIRMPAGE_MODEL,
        effort=summarize.FIRMPAGE_EFFORT, runner=runner, context=context,
    )


def _digest(source, runner, tmp_path):
    inputs = {
        "source_id": source.source_id, "firm": source.firm, "document_title": source.title,
        "url": source.url, "date": "", "native_source_path": "note.md", "kept_calls": [],
    }
    context = RecordingContext("support", tmp_path / "records", "digest")
    return llm.call_parsed(
        summarize.DIGEST_PROMPT, inputs, engine=summarize.DIGEST_ENGINE, model=summarize.DIGEST_MODEL,
        effort=summarize.DIGEST_EFFORT, runner=runner, template_vars={"memory": "Invented notes"},
        parser=summarize.parse_digest, context=context,
    )


def test_rich_batch_accounts_for_conflict_companions_no_call_and_failed_sources(rich):
    state = rich.status.state
    assert state.status == "partially_failed" and state.outputs_ready
    assert [(item.source_id, item.status) for item in rich.status.sources] == [
        (source.source_id, "failed" if source.source_id in RICH_FAILED_IDS else "completed")
        for source in RICH_SOURCES
    ]
    assert rich.included_source_ids == RICH_INCLUDED_IDS
    assert rich.failed_source_ids == RICH_FAILED_IDS
    assert rich.companion_groups == {"delta-pair": RICH_COMPANION_IDS}
    assert rich.expected_firms == RICH_FIRMS
    assert [unit.source_ids for unit in rich.plan.units if unit.group_id] == [RICH_COMPANION_IDS]
    assert len(rich.plan.units) == len(RICH_SOURCES) - 1
    assert rich.runner.companion_reads == [RICH_COMPANION_IDS[1]]
    # Delta's large- and small-cap calls form the one near-leaf cluster reconciliation judges.
    assert Counter(kind for kind, _ in rich.runner.calls) == {"analyze": 5, "check": 4, "near_leaf": 1}

    data = rc.load_results((rich.job_dir / "reconciled/results.json").read_text(encoding="utf-8"))
    assert [document.source_id for document in data.documents] == list(RICH_INCLUDED_IDS)
    with_calls = {document.source_id for document in data.documents
                  if rc.results_by_document(data)[document.document_version_id]}
    assert RICH_NO_CALL_ID not in with_calls and set(RICH_CONFLICT_IDS) <= with_calls
    [conflict] = [result for result in rc.results_by_firm(data) if result.firm == "Example Gamma Capital"]
    assert conflict.resolution.status == "unresolved"


def test_summary_runner_drives_engine_stages_without_touching_the_batch(rich, tmp_path):
    before = batch_snapshot(rich.job_dir)
    plan = batch.plan_summary(rich.job_dir, "support-engine")
    assert [source.source_id for source in plan.sources] == list(RICH_INCLUDED_IDS)
    assert [(firm.firm, firm.page) for firm in plan.firms] == list(RICH_FIRMS)
    verified = verify_batch_binding(rich.job_dir, plan)
    results_path = rich.job_dir / "reconciled/results.json"
    runner = SummaryRunner()
    digests = tmp_path / "digests"
    for source_id in RICH_INCLUDED_IDS:
        run_dir = verify_source_run(verified, plan, source_id)
        summarize.run_digests(
            run_dir, results_path, tmp_path / "out" / source_id, only={source_id}, runner=runner,
            context=RecordingContext("support", tmp_path / "records" / source_id, "digest"),
        )
        digests.mkdir(exist_ok=True)
        (digests / f"{source_id}.json").write_bytes((tmp_path / "out" / source_id / f"{source_id}.json").read_bytes())
    pages = tmp_path / "pages"
    written = summarize.run_firmpages(
        digests, results_path, pages, runner=runner,
        context=RecordingContext("support", tmp_path / "records" / "pages", "firm_page"),
    )
    binder = summarize.bind_pages(pages, tmp_path / "binder" / "binder.docx")

    assert runner.calls == [("digest", source_id) for source_id in RICH_INCLUDED_IDS] + [
        ("firm_page", firm) for firm, _ in RICH_FIRMS
    ]
    assert sorted(path.stem for path in written) == [page for _, page in RICH_FIRMS]
    text = "\n".join(paragraph.text for paragraph in Document(str(binder)).paragraphs)
    page_names = dict(RICH_FIRMS)
    for source in RICH_SOURCES:
        page = (pages / f"{page_names[source.firm]}.md").read_text(encoding="utf-8")
        assert (f"[{source.title}]({source.url})" in page) is not source.invalid
        assert (source.title in text) is not source.invalid
    assert "## Unresolved allocation calls" in (pages / "example-gamma-capital.md").read_text()
    assert batch_snapshot(rich.job_dir) == before


def test_summary_runner_rejects_extraction_prompts():
    prompt = "# Analyze\n\n## Machine-readable inputs\n" + json.dumps({"source_id": "x", "chunk_id": "c1"})
    runner = SummaryRunner()
    with pytest.raises(pytest.fail.Exception, match="non-summary prompt"):
        runner(["fake"], prompt)
    assert runner.calls == []


def test_summary_runner_answers_parse_and_list_source_links(tmp_path):
    runner = SummaryRunner()
    source = RICH_SOURCES[0]
    digest = _digest(source, runner, tmp_path)
    assert digest.attempts == 1
    assert (digest.payload["firm"], digest.payload["document_title"], digest.payload["url"]) == (
        source.firm, source.title, source.url,
    )
    assert digest.payload["themes"] and digest.payload["stances"] == []
    page = _firm_page("Example Gamma Capital", [{"title": "Note A", "url": "https://example.test/a"},
                                                {"title": "Note B", "url": ""}], runner, tmp_path)
    assert summarize.parse_firm_page(page) == page and page.startswith("# Example Gamma Capital\n")
    assert "## Sources\n- [Note A](https://example.test/a)\n- Note B" in page
    assert runner.calls == [("digest", source.source_id), ("firm_page", "Example Gamma Capital")]


def test_interrupt_fires_once_and_hook_runs_before_each_answer(tmp_path):
    seen = []
    call = ("firm_page", "Example Delta Research")
    runner = SummaryRunner(interrupt_at=call, on_call=lambda kind, key: seen.append((kind, key)))
    with pytest.raises(KeyboardInterrupt):
        _firm_page("Example Delta Research", [], runner, tmp_path)
    assert _firm_page("Example Delta Research", [], runner, tmp_path).startswith("# Example Delta Research")
    assert runner.calls == seen == [call, call]


def test_malformed_answers_get_one_repair(tmp_path):
    source = RICH_SOURCES[2]
    runner = SummaryRunner(malformed={("digest", source.source_id), ("firm_page", source.firm)})
    assert _digest(source, runner, tmp_path).attempts == 2
    assert _digest(source, runner, tmp_path).attempts == 1
    assert _firm_page(source.firm, [], runner, tmp_path).startswith(f"# {source.firm}")
    assert runner.calls == [("digest", source.source_id)] * 3 + [("firm_page", source.firm)] * 2


def test_batch_snapshot_ignores_summaries_and_locks(tmp_path):
    job = tmp_path / "job"
    (job / "checkpoints").mkdir(parents=True)
    (job / "checkpoints/unit.json").write_text("{}")
    before = batch_snapshot(job)
    assert before.keys() == {"checkpoints/unit.json"}
    (job / "summaries/first/work").mkdir(parents=True)
    (job / "summaries/first/work/page.md").write_text("# Page\n")
    (job / ".summary-runs.lock").write_text("")
    (job / "checkpoints/.writer.lock").write_text("")
    assert batch_snapshot(job) == before
    (job / "checkpoints/unit.json").write_text('{"changed": true}')
    assert batch_snapshot(job) != before


def test_authorization_helpers_match_the_loader(rich, tmp_path):
    plan = batch.plan_summary(rich.job_dir, "support-approval", stages=("digests",))
    approval = summary_authorization(plan)
    assert approval == SummaryAuthorization(plan.job_id, plan.summary_id, plan.sha256, plan.proposed_call_limit)
    approval.verify()
    path = tmp_path / "approval.json"
    written = write_summary_authorization(path, plan, call_limit=3)
    assert SummaryAuthorization.load(path) == written and written.call_limit == 3
    assert set(json.loads(path.read_text())) == {"job_id", "summary_id", "plan_sha256", "call_limit"}


def test_interrupt_binder_raises_once_then_binds(tmp_path):
    pages = tmp_path / "pages"
    pages.mkdir()
    (pages / "example-firm.md").write_text("# Example Firm\n\n## Sources\n- Note\n")
    original = summarize.bind_pages
    with interrupt_binder() as calls:
        with pytest.raises(KeyboardInterrupt):
            summarize.bind_pages(pages, tmp_path / "out" / "binder.docx")
        assert summarize.bind_pages(pages, tmp_path / "out" / "binder.docx").is_file()
    assert calls == [1, 2] and summarize.bind_pages is original


def test_completed_process_shape_is_plain_stdout():
    runner = SummaryRunner()
    completed = runner(["fake"], f"{summarize.FIRM_PAGE_PROMPT.read_text(encoding='utf-8')}\n\n## Machine-readable inputs\n"
                       + json.dumps({"firm": "Example Firm", "sources": []}))
    assert isinstance(completed, subprocess.CompletedProcess) and completed.returncode == 0
    assert completed.stdout.startswith("# Example Firm")
