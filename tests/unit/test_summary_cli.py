"""Operator summary commands over synthetic completed batches, without model calls."""

import csv
import json
from pathlib import Path

import pytest

from marketsrecon import llm
from marketsrecon.batch_cli import build_parser, main
from tests.summary_support import DEFAULT_SOURCES, CompletedBatch, complete_batch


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
        "plan": ("--job-dir", "--summary", "--through", "--title", "--format-markdown"),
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
    assert plan["settings"]["binder_title"] is None and plan["settings"]["format_markdown"] is False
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
    _, job = operator
    _invoke(capsys, "summary", "status", "--job-dir", job, "--summary", SUMMARY, code=1, error="Summary error:")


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
