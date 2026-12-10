"""Operator summary commands over synthetic completed batches, without model calls."""

import csv
import json
import os
import re
import shlex
from dataclasses import replace
from pathlib import Path

import pytest

from marketsrecon import llm
from marketsrecon import results as rc
from marketsrecon.batch_cli import build_parser, main
from marketsrecon.batch_store import JobStore
from marketsrecon.summary_dispatch import read_summary_calls
from marketsrecon.summary_store import SummaryStore
from tests.summary_support import (
    DEFAULT_SOURCES,
    RICH_FIRMS,
    RICH_INCLUDED_IDS,
    RICH_SOURCES,
    CompletedBatch,
    SummaryRunner,
    batch_snapshot,
    complete_batch,
)


SUMMARY = "client-binder"


@pytest.fixture(autouse=True)
def _disable_live_transport(monkeypatch):
    def reject(*args):
        pytest.fail("unexpected attempt to dispatch without the injected runner")

    monkeypatch.setattr(llm, "_default_runner", reject)


def _no_calls(command, prompt):
    pytest.fail("summary command dispatched a model call")


@pytest.fixture
def operator(tmp_path, monkeypatch) -> tuple[CompletedBatch, Path]:
    """A completed batch, with the working directory set to an unrelated operator folder."""
    completed = complete_batch(tmp_path)
    outside = tmp_path / "operator"
    outside.mkdir()
    monkeypatch.chdir(outside)
    return completed, Path("..") / completed.job_dir.name


def _invoke(capsys, *args, code=0, error=None):
    assert main([str(arg) for arg in args], runner=_no_calls) == code
    captured = capsys.readouterr()
    if error is not None:
        assert error in captured.err
        assert captured.out == ""
        return None
    assert not captured.err
    return json.loads(captured.out)


def _summary_files(job_dir):
    root = job_dir / "summaries"
    return sorted(path.relative_to(root).as_posix() for path in root.rglob("*")) if root.exists() else []


def test_summary_help_lists_each_command(capsys):
    with pytest.raises(SystemExit) as exit_info:
        build_parser().parse_args(["summary", "--help"])
    assert exit_info.value.code == 0
    usage = capsys.readouterr().out
    for command in ("plan", "start", "status", "resume"):
        assert command in usage

    expected = {
        "plan": ("--job-dir", "--summary", "--through", "--title", "--format-markdown", "--no-format-markdown"),
        "start": ("--job-dir", "--summary", "--authorization"),
        "status": ("--job-dir", "--summary"),
        "resume": ("--job-dir", "--summary", "--authorization"),
    }
    for command, options in expected.items():
        with pytest.raises(SystemExit) as exit_info:
            build_parser().parse_args(["summary", command, "--help"])
        assert exit_info.value.code == 0
        text = capsys.readouterr().out
        for option in options:
            assert option in text
        assert ("--authorization" in text) == (command in ("start", "resume"))


@pytest.mark.parametrize(("through", "stages"), [
    ("digests", ["digests"]),
    ("firm-pages", ["digests", "firm_pages"]),
    ("binder", ["digests", "firm_pages", "binder"]),
])
def test_summary_plan_selects_stages_through_the_last_stage(operator, capsys, through, stages):
    completed, job = operator
    plan = _invoke(capsys, "summary", "plan", "--job-dir", job, "--summary", SUMMARY, "--through", through)

    assert len(plan["summary_plan_sha256"]) == 64
    assert plan["stages"] == stages
    assert plan["job_id"] == completed.plan.job_id
    assert plan["summary_id"] == SUMMARY
    assert plan["batch"]["batch_plan_sha256"] == completed.plan.sha256
    assert [source["source_id"] for source in plan["sources"]] == [source.source_id for source in DEFAULT_SOURCES]
    assert bool(plan["firms"]) == (through != "digests")
    assert plan["proposed_call_limit"] > 0
    assert plan["settings"]["binder_title"] is None
    assert plan["settings"]["format_markdown"] is (through == "binder")
    # Re-planning identical content returns the same sealed plan.
    again = _invoke(capsys, "summary", "plan", "--job-dir", job, "--summary", SUMMARY, "--through", through)
    assert again == plan
    assert (completed.job_dir / "summaries" / SUMMARY / "plan.json").is_file()
    assert not (Path.cwd() / "summaries").exists()


def test_summary_plan_defaults_to_the_binder_with_its_options(operator, capsys):
    _, job = operator
    plan = _invoke(capsys, "summary", "plan", "--job-dir", job, "--summary", SUMMARY,
                   "--title", "Synthetic market views", "--format-markdown")
    assert plan["stages"] == ["digests", "firm_pages", "binder"]
    assert plan["settings"]["binder_title"] == "Synthetic market views"
    assert plan["settings"]["format_markdown"] is True


@pytest.mark.parametrize(("through", "option", "formatted"), [
    ("binder", ("--no-format-markdown",), False),
    ("binder", ("--format-markdown",), True),
    ("firm-pages", ("--no-format-markdown",), False),
])
def test_summary_plan_freezes_the_requested_binder_formatting(operator, capsys, through, option, formatted):
    _, job = operator
    plan = _invoke(capsys, "summary", "plan", "--job-dir", job, "--summary", SUMMARY, "--through", through, *option)
    assert plan["settings"]["format_markdown"] is formatted


@pytest.mark.parametrize("option", [("--title", "Synthetic market views"), ("--format-markdown",)])
def test_summary_plan_refuses_binder_options_without_the_binder(operator, capsys, option):
    completed, job = operator
    _invoke(capsys, "summary", "plan", "--job-dir", job, "--summary", SUMMARY, "--through", "firm-pages",
            *option, code=1, error="Summary error: Binder options require the binder stage")
    assert not (completed.job_dir / "summaries" / SUMMARY / "plan.json").exists()


def test_summary_plan_refuses_a_batch_that_is_not_complete(tmp_path, monkeypatch, capsys):
    intake = tmp_path / "intake"
    (intake / "markdown").mkdir(parents=True)
    (intake / "markdown" / "note.md").write_text("A synthetic note about an illustrative portfolio.\n", encoding="utf-8")
    with (intake / "sources.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(("firm", "source", "url", "local_file"))
        writer.writerow(("Example Gamma Capital", "Synthetic note", "https://example.test/note", "markdown/note.md"))
    outside = tmp_path / "operator"
    outside.mkdir()
    monkeypatch.chdir(outside)
    job = Path("..") / "job"

    queued = _invoke(capsys, "plan", "--sources", Path("..") / "intake" / "sources.csv", "--job-dir", job)
    assert queued["plan_sha256"]
    _invoke(capsys, "summary", "plan", "--job-dir", job, "--summary", SUMMARY,
            code=1, error="Batch job must be completed or partially failed with outputs ready")
    assert not (tmp_path / "job" / "summaries" / SUMMARY / "plan.json").exists()


def test_summary_status_before_start_is_queued_and_unready(operator, capsys):
    _, job = operator
    plan = _invoke(capsys, "summary", "plan", "--job-dir", job, "--summary", SUMMARY)
    status = _invoke(capsys, "summary", "status", "--job-dir", job, "--summary", SUMMARY)

    assert status["state"]["status"] == "queued"
    assert status["state"]["plan_sha256"] == plan["summary_plan_sha256"]
    assert status["state"]["outputs_ready"] is False
    assert status["selected_stages"] == ["digests", "firm_pages", "binder"]
    assert [(stage["stage"], stage["status"], stage["completed"]) for stage in status["stages"]] == [
        ("digests", "queued", 0), ("firm_pages", "queued", 0), ("binder", "queued", 0),
    ]
    assert [stage["expected"] for stage in status["stages"]] == [len(plan["sources"]), len(plan["firms"]), 1]
    assert {item["status"] for item in status["items"]} == {"queued"}
    assert status["attempts"] == [] and status["completed_stages"] == [] and status["outputs"] == {}
    assert status["binding_error"] is None
    assert status["calls_used"] == 0
    assert status["call_limit"] is None and status["calls_remaining"] is None


def test_summary_status_requires_a_summary_plan(operator, capsys):
    completed, job = operator
    missing = f"Summary error: No summary plan exists for summary ID {SUMMARY}; run summary plan first"
    for command in ("status", "start", "resume"):
        _invoke(capsys, "summary", command, "--job-dir", job, "--summary", SUMMARY, code=1, error=missing)
    assert not (completed.job_dir / "summaries" / SUMMARY).exists()


def test_summary_start_and_resume_require_a_matching_authorization(operator, capsys):
    completed, job = operator
    plan = _invoke(capsys, "summary", "plan", "--job-dir", job, "--summary", SUMMARY)
    before = _summary_files(completed.job_dir)

    for command in ("start", "resume"):
        _invoke(capsys, "summary", command, "--job-dir", job, "--summary", SUMMARY,
                code=1, error="Summary owner authorization is required")

    approval = Path("summary-approval.json")
    approval.write_text(json.dumps({
        "job_id": plan["job_id"], "summary_id": SUMMARY, "plan_sha256": "0" * 64,
        "call_limit": plan["proposed_call_limit"],
    }), encoding="utf-8")
    for command in ("start", "resume"):
        _invoke(capsys, "summary", command, "--job-dir", job, "--summary", SUMMARY, "--authorization", approval,
                code=1, error="Summary authorization must match this summary plan")

    approval.write_text("{", encoding="utf-8")
    _invoke(capsys, "summary", "start", "--job-dir", job, "--summary", SUMMARY, "--authorization", approval,
            code=1, error="Cannot read owner authorization")
    _invoke(capsys, "summary", "start", "--job-dir", job, "--summary", SUMMARY,
            "--authorization", "missing-approval.json", code=1, error="Cannot read owner authorization")

    status = _invoke(capsys, "summary", "status", "--job-dir", job, "--summary", SUMMARY)
    assert status["state"]["status"] == "queued"
    assert status["calls_used"] == 0 and status["call_limit"] is None
    assert status["attempts"] == []
    assert _summary_files(completed.job_dir) == before


# --------------------------------------------------------------------------- #
# Summary runs through the operator commands, with an injected fake runner
# --------------------------------------------------------------------------- #

_RICH_CALLS = [("digest", source_id) for source_id in RICH_INCLUDED_IDS] + [
    ("firm_page", firm) for firm, _ in RICH_FIRMS
]


@pytest.fixture(scope="module")
def rich(tmp_path_factory) -> CompletedBatch:
    return complete_batch(tmp_path_factory.mktemp("summary-cli"), RICH_SOURCES)


@pytest.fixture
def rich_operator(rich, tmp_path, monkeypatch) -> tuple[CompletedBatch, Path]:
    """The shared rich batch, with the working directory set to an unrelated operator folder."""
    outside = tmp_path / "operator"
    outside.mkdir()
    monkeypatch.chdir(outside)
    return rich, Path(os.path.relpath(rich.job_dir, outside))


def _run(capsys, runner, *args, code=0, error=None):
    assert main([str(arg) for arg in args], runner=runner) == code
    captured = capsys.readouterr()
    if error is not None:
        assert error in captured.err
        assert captured.out == ""
        return None
    assert not captured.err
    return json.loads(captured.out)


def _approve(plan, path, *, call_limit=None):
    limit = plan["proposed_call_limit"] if call_limit is None else call_limit
    path.write_text(json.dumps({
        "job_id": plan["job_id"], "summary_id": plan["summary_id"],
        "plan_sha256": plan["summary_plan_sha256"], "call_limit": limit,
    }), encoding="utf-8")
    return path


def _summary_args(command, job, summary, approval=None):
    args = ["summary", command, "--summary", summary]
    if approval is not None:
        args += ["--authorization", approval]
    if command in ("start", "resume"):
        # The in-process worker keeps the fake runner's recorded calls visible to the test.
        args += ["--workers", "1"]
    return [*args, "--job-dir", job]


def test_summary_commands_run_interrupt_and_resume_from_outside_the_job(rich_operator, capsys):
    completed, job = rich_operator
    summary = "cli-flow"
    before = batch_snapshot(completed.job_dir)
    plan = _invoke(capsys, "summary", "plan", "--summary", summary, "--title", "Example outlook binder",
                   "--job-dir", job)
    assert plan["stages"] == ["digests", "firm_pages", "binder"]
    assert plan["settings"]["binder_title"] == "Example outlook binder"
    approval = _approve(plan, Path("summary-approval.json"))

    interrupted_at = RICH_INCLUDED_IDS[2]
    runner = SummaryRunner(interrupt_at=("digest", interrupted_at))
    _run(capsys, runner, *_summary_args("start", job, summary, approval),
         code=130, error="Summary operation interrupted.")
    assert runner.calls == _RICH_CALLS[:3]

    status = _invoke(capsys, *_summary_args("status", job, summary))
    assert status["state"]["status"] == "interrupted" and status["state"]["outputs_ready"] is False
    assert [(stage["stage"], stage["status"], stage["completed"], stage["expected"]) for stage in status["stages"]] == [
        ("digests", "interrupted", 2, 5), ("firm_pages", "queued", 0, 3), ("binder", "queued", 0, 1),
    ]
    assert status["completed_stages"] == [] and status["outputs"] == {} and status["binding_error"] is None
    assert (status["calls_used"], status["call_limit"]) == (3, plan["proposed_call_limit"])
    assert status["calls_remaining"] == plan["proposed_call_limit"] - 3
    # The batch's reconciled result stays available while summaries are pending.
    batch_status = _invoke(capsys, "status", "--job-dir", job)
    assert batch_status["state"]["outputs_ready"] is True and "reconcile" in batch_status["completed_outputs"]

    resumed_runner = SummaryRunner()
    resumed = _run(capsys, resumed_runner, *_summary_args("resume", job, summary, approval))

    # Finished digests make no new calls; the interrupted digest restarts.
    assert resumed_runner.calls == _RICH_CALLS[2:]
    assert resumed["state"]["status"] == "completed" and resumed["state"]["outputs_ready"] is True
    assert resumed["completed_stages"] == ["digests", "firm_pages", "binder"]
    assert [len(resumed["outputs"][stage]) for stage in resumed["completed_stages"]] == [5, 3, 1]
    [binder] = resumed["outputs"]["binder"]
    binder = Path(binder)
    assert binder.is_absolute() and binder.name == "binder.docx" and binder.is_file()
    assert binder.is_relative_to(completed.job_dir / "summaries" / summary)
    assert resumed["calls_used"] == len(_RICH_CALLS) + 1
    assert _invoke(capsys, *_summary_args("status", job, summary)) == resumed
    assert batch_snapshot(completed.job_dir) == before
    assert sorted(path.name for path in Path.cwd().iterdir()) == ["summary-approval.json"]


@pytest.mark.parametrize(("through", "stages", "calls"), [
    ("digests", ["digests"], len(RICH_INCLUDED_IDS)),
    ("firm-pages", ["digests", "firm_pages"], len(_RICH_CALLS)),
    ("binder", ["digests", "firm_pages", "binder"], len(_RICH_CALLS)),
])
def test_summary_commands_run_each_stage_selection(rich_operator, capsys, through, stages, calls):
    completed, job = rich_operator
    summary = f"cli-{through}"
    plan = _invoke(capsys, "summary", "plan", "--summary", summary, "--through", through, "--job-dir", job)
    runner = SummaryRunner()

    result = _run(capsys, runner, *_summary_args("start", job, summary, _approve(plan, Path("approval.json"))))

    assert runner.calls == _RICH_CALLS[:calls]
    assert result["state"]["outputs_ready"] is True
    assert result["selected_stages"] == result["completed_stages"] == stages
    assert list(result["outputs"]) == stages
    suffixes = {"digests": ".json", "firm_pages": ".md", "binder": ".docx"}
    for stage in stages:
        assert {Path(path).suffix for path in result["outputs"][stage]} == {suffixes[stage]}
    root = completed.job_dir / "summaries" / summary
    assert (root / "work" / "binder").exists() == ("binder" in stages)
    assert (root / "work" / "firm-pages").exists() == ("firm_pages" in stages)


def test_batch_and_summary_commands_refuse_to_run_together(rich_operator, capsys):
    completed, job = rich_operator
    frozen = completed.plan
    batch_approval = Path("batch-approval.json")
    batch_approval.write_text(json.dumps({
        "job_id": frozen.job_id, "plan_sha256": frozen.sha256, "call_limit": frozen.proposed_call_limit,
    }), encoding="utf-8")
    plan = _invoke(capsys, "summary", "plan", "--summary", "cli-busy", "--through", "digests", "--job-dir", job)
    approval = _approve(plan, Path("summary-approval.json"))
    before = batch_snapshot(completed.job_dir)
    refused = []

    def during_run(kind, key):
        if refused:
            return
        for command in ("resume", "start"):
            _run(capsys, _no_calls, command, "--authorization", batch_approval, "--job-dir", job,
                 code=1, error="Batch error: A summary run for this batch is running (cli-busy)")
            refused.append(command)

    result = _run(capsys, SummaryRunner(on_call=during_run), *_summary_args("start", job, "cli-busy", approval))
    assert refused == ["resume", "start"] and result["state"]["outputs_ready"] is True
    assert batch_snapshot(completed.job_dir) == before

    other = _invoke(capsys, "summary", "plan", "--summary", "cli-busy-later", "--through", "digests",
                    "--job-dir", job)
    later = _approve(other, Path("later-approval.json"))
    with JobStore(completed.job_dir).writer():
        for command in ("start", "resume"):
            _run(capsys, _no_calls, *_summary_args(command, job, "cli-busy-later", later),
                 code=1, error="Summary error: Batch job is busy (processing, status, or summary planning)")
        _run(capsys, _no_calls, "summary", "plan", "--summary", "cli-busy-third", "--job-dir", job,
             code=1, error="Summary error: Cannot plan the summary while the batch or summary run is active")
    status = _invoke(capsys, *_summary_args("status", job, "cli-busy-later"))
    assert status["state"]["status"] == "queued" and status["calls_used"] == 0


def test_summary_dispatch_stops_on_authorization_and_limit_at_start_and_after_resume(rich_operator, capsys):
    _, job = rich_operator
    summary = "cli-limit"
    plan = _invoke(capsys, "summary", "plan", "--summary", summary, "--job-dir", job)
    limited = _approve(plan, Path("limited-approval.json"), call_limit=2)
    runner = SummaryRunner()

    _run(capsys, runner, *_summary_args("start", job, summary, limited),
         code=1, error="Summary error: Authorized summary call limit exhausted (2 used)")
    assert runner.calls == _RICH_CALLS[:2]
    status = _invoke(capsys, *_summary_args("status", job, summary))
    assert status["state"]["status"] == "failed" and status["state"]["outputs_ready"] is False
    assert (status["calls_used"], status["call_limit"], status["calls_remaining"]) == (2, 2, 0)

    mismatched = Path("mismatched-approval.json")
    mismatched.write_text(json.dumps({
        "job_id": plan["job_id"], "summary_id": summary, "plan_sha256": "0" * 64, "call_limit": 100,
    }), encoding="utf-8")
    for approval, error in (
        (None, "Summary owner authorization is required"),
        (mismatched, "Summary authorization must match this summary plan"),
        (limited, "Authorized summary call limit exhausted (2 used)"),
    ):
        _run(capsys, runner, *_summary_args("resume", job, summary, approval), code=1, error=error)
    assert runner.calls == _RICH_CALLS[:2]
    assert _invoke(capsys, *_summary_args("status", job, summary))["calls_used"] == 2

    approved = _approve(plan, Path("summary-approval.json"))
    resumed = _run(capsys, runner, *_summary_args("resume", job, summary, approved))
    assert resumed["state"]["outputs_ready"] is True
    assert runner.calls == _RICH_CALLS
    assert resumed["calls_used"] == len(_RICH_CALLS)


def test_summary_status_reports_stale_results_and_fails_on_changed_summary_records(tmp_path, monkeypatch, capsys):
    completed = complete_batch(tmp_path, RICH_SOURCES)
    outside = tmp_path / "operator"
    outside.mkdir()
    monkeypatch.chdir(outside)
    job = Path("..") / completed.job_dir.name
    summaries = {}
    for summary, through in (("cli-kept", "digests"), ("cli-pages", "firm-pages")):
        plan = _invoke(capsys, "summary", "plan", "--summary", summary, "--through", through, "--job-dir", job)
        summaries[summary] = _approve(plan, Path(f"{summary}.json"))
        _run(capsys, SummaryRunner(), *_summary_args("start", job, summary, summaries[summary]))

    # A changed summary artifact fails status and resume with an explicit error.
    status = _invoke(capsys, *_summary_args("status", job, "cli-pages"))
    page = Path(status["outputs"]["firm_pages"][0])
    page.write_text(page.read_text(encoding="utf-8") + "\nAn added invented sentence.\n", encoding="utf-8")
    changed = "Summary error: Summary artifact does not match its receipt: work/firm-pages/"
    _invoke(capsys, *_summary_args("status", job, "cli-pages"), code=1, error=changed)
    _run(capsys, _no_calls, *_summary_args("resume", job, "cli-pages", summaries["cli-pages"]),
         code=1, error=changed)

    # A changed summary record fails with a summary error naming the record.
    receipt = next((completed.job_dir / "summaries" / "cli-pages" / "checkpoints" / "digests").glob("*.json"))
    receipt.write_text(receipt.read_text(encoding="utf-8").replace('"digest"', '"firm_page"', 1), encoding="utf-8")
    _invoke(capsys, *_summary_args("status", job, "cli-pages"), code=1,
            error="Summary error: Summary record checksum or format is invalid: checkpoints/digests/")

    # Changed authoritative results make the summary plan stale: status reports it, resume fails.
    path = completed.job_dir / "reconciled" / "results.json"
    data = rc.load_results(path.read_text(encoding="utf-8"))
    failure = data.failures[0]
    changed = replace(data, failures=(replace(failure, message=f"{failure.message} Revised."), *data.failures[1:]))
    path.write_text(rc.dumps(replace(changed, content_sha256=rc.content_sha256(changed))), encoding="utf-8")

    stale = _invoke(capsys, *_summary_args("status", job, "cli-kept"))
    assert "new summary plan" in stale["binding_error"]
    assert stale["state"]["outputs_ready"] is False
    assert stale["outputs"] == {} and stale["completed_stages"] == []
    _run(capsys, _no_calls, *_summary_args("resume", job, "cli-kept", summaries["cli-kept"]),
         code=1, error="new summary plan")
    _run(capsys, _no_calls, "summary", "plan", "--summary", "cli-replacement", "--job-dir", job,
         code=1, error="Summary error:")


def _readme_summary_section():
    readme = (Path(__file__).parents[2] / "README.md").read_text(encoding="utf-8")
    start = readme.index("## Summarize a completed batch")
    return readme[start:readme.index("\n## ", start + 1)]


def test_documented_summary_commands_run_as_written(tmp_path, monkeypatch, capsys):
    completed = complete_batch(tmp_path, RICH_SOURCES, name="batch")
    section = _readme_summary_section()
    prefix = [".venv/bin/python", "-m", "marketsrecon.batch_cli"]
    commands = []
    for block in re.findall(r"```sh\n(.*?)```", section, re.S):
        for line in block.splitlines():
            argv = shlex.split(line.replace("$JOB_DIR", str(tmp_path)))
            assert argv[:3] == prefix
            commands.append(argv[3:])
    assert [argv[:2] for argv in commands] == [
        ["summary", "plan"], ["summary", "start"], ["summary", "status"], ["summary", "resume"],
    ]
    [template] = re.findall(r"```json\n(.*?)```", section, re.S)
    outside = tmp_path / "operator"
    outside.mkdir()
    monkeypatch.chdir(outside)

    plan = _run(capsys, _no_calls, *commands[0])
    assert (plan["summary_id"], plan["job_id"]) == ("client-binder", completed.plan.job_id)
    assert plan["stages"] == ["digests", "firm_pages", "binder"]
    approval = json.loads(template)
    assert set(approval) == {"job_id", "summary_id", "plan_sha256", "call_limit"}
    approval.update(job_id=plan["job_id"], plan_sha256=plan["summary_plan_sha256"],
                    call_limit=plan["proposed_call_limit"])
    assert approval["summary_id"] == plan["summary_id"]
    (tmp_path / "summary-approval.json").write_text(json.dumps(approval), encoding="utf-8")

    _run(capsys, SummaryRunner(interrupt_at=("firm_page", RICH_FIRMS[0][0])), *commands[1],
         code=130, error="Summary operation interrupted.")
    status = _run(capsys, _no_calls, *commands[2])
    assert [stage["status"] for stage in status["stages"]] == ["completed", "interrupted", "queued"]
    # The documented commands use the default worker count, so firm pages run
    # in worker processes, and pages that finished before the stop are kept.
    pending = sorted(item["key"] for item in status["items"]
                     if item["stage"] == "firm_pages" and item["status"] != "completed")
    assert RICH_FIRMS[0][1] in pending
    resumed = _run(capsys, SummaryRunner(), *commands[3])
    store = SummaryStore(completed.job_dir, "client-binder")
    pages = {attempt.attempt_id: attempt.unit_id for attempt in store.attempts()}
    new_calls = read_summary_calls(store)[status["calls_used"]:]
    assert {call.stage for call in new_calls} == {"firm_page"}
    assert sorted(pages[call.attempt_id] for call in new_calls) == pending
    assert resumed["workers"] == 3
    assert resumed["state"]["outputs_ready"] is True
    assert all(Path(path).is_relative_to(tmp_path / "batch" / "summaries" / "client-binder")
               for paths in resumed["outputs"].values() for path in paths)
    assert list(outside.iterdir()) == []
