import csv
import json
import shutil
import stat
import subprocess
from pathlib import Path

from marketsrecon.batch_cli import main


NOTE = "Read the introduction and conclusion together."


def _inputs(tmp_path, *, labels=None, paired_pdf=False):
    intake = tmp_path / "intake"
    markdown = intake / "markdown"
    markdown.mkdir(parents=True)
    pdf = None
    if paired_pdf:
        pdf = intake / "pdfs" / "introduction.pdf"
        pdf.parent.mkdir()
        shutil.copyfile(Path(__file__).parents[1] / "fixtures" / "printed_page.pdf", pdf)
    columns = ["firm", "source", "url", "local_file", "pdf_file"]
    if labels is not None:
        columns.append("group")
    sources = intake / "sources.csv"
    with sources.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        for index, title in enumerate(("Overview", "Introduction", "Conclusion")):
            document = markdown / f"{title.lower()}.md"
            document.write_text(f"This synthetic document describes the {title.lower()} of a portfolio.\n", encoding="utf-8")
            row = {
                "firm": "Sample Firm", "source": title, "url": f"https://example.com/{title.lower()}",
                "local_file": document.relative_to(intake),
                "pdf_file": pdf.relative_to(intake) if pdf is not None and index == 1 else "",
            }
            if labels is not None:
                row["group"] = labels[index]
            writer.writerow(row)
    return sources, pdf


class _Runner:
    def __init__(self):
        self.resolver_calls = 0
        self.extracted = []
        self.interrupt_on = None

    def __call__(self, command, prompt):
        inputs = json.loads(prompt.rsplit("## Machine-readable inputs\n", 1)[1])
        if "sources" in inputs:
            self.resolver_calls += 1
            members = [row["source_id"] for row in reversed(inputs["sources"][1:])]
            payload = {"groups": [{"source_ids": members, "note": NOTE}], "unmatched_notes": []}
        else:
            source = inputs["source_id"]
            self.extracted.append(source)
            if source == self.interrupt_on:
                raise KeyboardInterrupt
            payload = {"summary": "No directional view.", "candidates": []}
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(payload), stderr="")


def _invoke(capsys, runner, job, *args, code=0, error=None):
    # The in-process worker keeps the fake runner's recorded calls visible to the test.
    workers = ("--workers", "1") if args[0] in ("start", "resume") else ()
    assert main([*map(str, args), *workers, "--job-dir", str(job)], runner=runner) == code
    captured = capsys.readouterr()
    if error is not None:
        assert error in captured.err
        assert captured.out == ""
        return None
    assert not captured.err
    return json.loads(captured.out)


def _approval(path, preview, key, *, limit):
    path.write_text(json.dumps({"job_id": preview["job_id"], key: preview[key], "call_limit": limit}), encoding="utf-8")
    return path


def test_cli_uses_manifest_relative_paths_and_resumes_a_column_group(tmp_path, monkeypatch, capsys):
    sources, pdf = _inputs(tmp_path, labels=("", "paired", "paired"), paired_pdf=True)
    job = tmp_path / "job"
    job.mkdir()
    job.chmod(0o755)
    outside = tmp_path / "operator"
    outside.mkdir()
    monkeypatch.chdir(outside)
    runner = _Runner()

    plan = _invoke(capsys, runner, job, "plan", "--sources", Path("..") / "intake" / sources.name)
    assert stat.S_IMODE(job.stat().st_mode) == 0o700
    first, paired, last = plan["manifest"]["sources"]
    assert paired["local_file"]["path"] == str(sources.parent / "markdown" / "introduction.md")
    assert paired["pdf_file"]["path"] == str(pdf)
    assert paired["url"] == "https://example.com/introduction"
    group_ids = [paired["source_id"], last["source_id"]]
    assert plan["units"][1]["source_ids"] == group_ids
    assert plan["units"][1]["group_id"] == "paired"
    staged = _invoke(capsys, runner, job, "status")
    assert staged["calls_used"] == 0 and staged["state"]["status"] == "queued"
    assert [source["status"] for source in staged["sources"]] == ["queued"] * 3
    assert staged["selected_outputs"] == ["reconcile", "export"]
    assert not runner.extracted and runner.resolver_calls == 0

    _invoke(capsys, runner, job, "start", code=1, error="Batch owner authorization is required")
    approval = tmp_path / "approved.json"
    _approval(approval, {**plan, "plan_sha256": "0" * 64}, "plan_sha256", limit=100)
    _invoke(capsys, runner, job, "start", "--authorization", approval,
            code=1, error="Batch authorization must match this job and frozen plan")
    assert not runner.extracted

    _approval(approval, plan, "plan_sha256", limit=100)
    runner.interrupt_on = group_ids[-1]
    _invoke(capsys, runner, job, "start", "--authorization", approval, code=130, error="interrupted")
    stopped = _invoke(capsys, runner, job, "status")
    assert stopped["state"]["status"] == "interrupted"
    assert not stopped["state"]["outputs_ready"]
    assert [source["status"] for source in stopped["sources"]] == ["completed", "interrupted", "interrupted"]
    assert stopped["calls_used"] == len(runner.extracted)
    assert stopped["calls_remaining"] == 100 - stopped["calls_used"]
    _invoke(capsys, runner, job, "resume", code=1, error="Batch owner authorization is required")
    assert stopped["calls_used"] == len(runner.extracted)

    runner.interrupt_on = None
    complete = _invoke(capsys, runner, job, "resume", "--authorization", approval)
    assert complete["state"]["status"] == "completed" and complete["state"]["outputs_ready"]
    assert complete["completed_outputs"] == ["reconcile", "export"]
    assert runner.extracted.count(first["source_id"]) == 1
    assert runner.extracted[stopped["calls_used"]] == group_ids[0]
    assert runner.resolver_calls == 0
    assert (job / "reconciled" / "results.json").is_file()
    assert (job / "exports" / "output-client.xlsx").is_file()
    assert stat.S_IMODE(job.stat().st_mode) == 0o700
    assert Path.cwd() == outside


def test_cli_rejects_a_nonempty_public_job_directory_without_writing(tmp_path, capsys):
    sources, _ = _inputs(tmp_path)
    job = tmp_path / "shared"
    job.mkdir()
    job.chmod(0o755)
    original = job / "original.txt"
    original.write_text("Existing shared content.", encoding="utf-8")
    runner = _Runner()

    _invoke(capsys, runner, job, "plan", "--sources", sources,
            code=1, error="Job directory must be private")

    assert list(job.iterdir()) == [original]
    assert stat.S_IMODE(job.stat().st_mode) == 0o755
    assert original.read_text(encoding="utf-8") == "Existing shared content."
    assert runner.resolver_calls == 0 and not runner.extracted


def test_cli_resolves_notes_once_and_charges_grouping_to_start_and_resume(tmp_path, capsys):
    sources, _ = _inputs(tmp_path)
    job = tmp_path / "job"
    notes = tmp_path / "group-notes.txt"
    notes.write_text(NOTE + "\n", encoding="utf-8")
    runner = _Runner()
    request = _invoke(capsys, runner, job, "group", "preview", "--sources", sources, "--group-notes", notes)
    assert request["call_limit"] == 1
    resolve = ("group", "resolve", "--request-sha256", request["request_sha256"])
    plan_args = ("plan", "--sources", sources, "--group-notes", notes, "--reconcile-only")
    _invoke(capsys, runner, job, *plan_args, code=1, error="Missing group resolution attempt")
    _invoke(capsys, runner, job, *resolve, code=1, error="Grouping owner authorization is required")
    assert _invoke(capsys, runner, job, "status")["calls_used"] == 0
    assert runner.resolver_calls == 0 and not runner.extracted

    group_auth = _approval(tmp_path / "group-approval.json", request, "request_sha256", limit=1)
    binding = _invoke(capsys, runner, job, *resolve, "--authorization", group_auth)
    assert binding == _invoke(capsys, runner, job, *resolve, "--authorization", group_auth)
    assert runner.resolver_calls == 1 and not runner.extracted

    plan = _invoke(capsys, runner, job, *plan_args)
    assert plan["grouping"] == binding
    assert binding["groups"][0]["source_ids"] == [row["source_id"] for row in plan["manifest"]["sources"][1:]]
    assert binding["warnings"] == []
    batch_auth = _approval(tmp_path / "batch-approval.json", plan, "plan_sha256", limit=1)
    for operation in ("start", "resume"):
        _invoke(capsys, runner, job, operation, "--authorization", batch_auth, code=1, error="call limit")
        blocked = _invoke(capsys, runner, job, "status")
        assert blocked["calls_used"] == 1 and blocked["calls_remaining"] == 0
        assert not blocked["state"]["outputs_ready"]
        assert runner.resolver_calls == 1 and not runner.extracted

    _approval(batch_auth, plan, "plan_sha256", limit=100)
    complete = _invoke(capsys, runner, job, "resume", "--authorization", batch_auth)
    assert complete["state"]["outputs_ready"]
    assert complete["completed_outputs"] == ["reconcile"]
    assert runner.resolver_calls == 1 and len(runner.extracted) == 3
    assert complete["calls_used"] == 4


def test_cli_reports_bad_inputs_and_invalid_authorization_without_dispatch(tmp_path, capsys):
    sources, pdf = _inputs(tmp_path, paired_pdf=True)
    job = tmp_path / "job"
    runner = _Runner()
    pdf.unlink()
    _invoke(capsys, runner, job, "plan", "--sources", sources, code=1, error="Invalid source input at CSV row 3")
    assert not (job / "plan.json").exists()
    authorization = tmp_path / "malformed.json"
    authorization.write_text("{", encoding="utf-8")
    _invoke(capsys, runner, job, "start", "--authorization", authorization, code=1,
            error="Cannot read owner authorization")
    assert runner.resolver_calls == 0 and not runner.extracted
