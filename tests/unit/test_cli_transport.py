"""The default CLI transport, driven through ``llm.call_parsed`` with a fake process launcher.

The launcher never starts a model CLI: it records the request and starts a
local Python process that captures stdin and prints canned provider output.
"""

import hashlib
import json
import os
import stat
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pypdfium2
import pytest

from marketsrecon import cli_transport, llm, page_render, summarize, transport_inputs
from marketsrecon.cli_transport import CliTransport
from marketsrecon.recording import RecordingContext, RecordingError, VisualPdfRequest
from tests.unit.test_page_render import MIXED, synthetic_pdf

CLAUDE_MODEL = "claude-haiku-5-5"
CODEX_MODEL = "gpt-6.2-sol"
ANSWER = '{"judgment": "absent"}'

_ECHO = (
    "import sys; open(sys.argv[1], 'wb').write(sys.stdin.buffer.read()); "
    "sys.stdout.write(open(sys.argv[2], encoding='utf-8').read()); "
    "sys.stderr.write(bytes.fromhex(sys.argv[3]).decode()); sys.exit(int(sys.argv[4]))"
)


def _lines(*events):
    return "".join(json.dumps(event) + "\n" for event in events)


def claude_success(text=ANSWER, *, model=CLAUDE_MODEL, turns=1, stop="end_turn", output_tokens=10, extra=()):
    return _lines(
        {"type": "system", "subtype": "init"}, *extra,
        {"type": "assistant", "message": {"content": [{"type": "text", "text": text}], "stop_reason": stop}},
        {"type": "result", "result": text, "is_error": False, "num_turns": turns, "modelUsage": {model: {}},
         "usage": {"input_tokens": 5, "output_tokens": output_tokens}, "total_cost_usd": 0.001},
    )


def codex_success(text=ANSWER, *, usage=None, items=(), notices=()):
    return _lines(
        {"type": "thread.started"}, *notices, {"type": "turn.started"}, *items,
        {"type": "item.completed", "item": {"id": "a", "type": "agent_message", "text": text}},
        {"type": "turn.completed", "usage": usage or {"input_tokens": 5, "output_tokens": 10}},
    )


class Launcher:
    """Fake ``Popen``: records each launch and replies from a list of (stdout, stderr, exit)."""

    def __init__(self, tmp_path, replies):
        self.tmp_path = tmp_path
        self.replies = list(replies)
        self.launches = []

    def __call__(self, argv, **settings):
        cwd = Path(settings["cwd"])
        assert cwd.is_dir() and stat.S_IMODE(cwd.stat().st_mode) == 0o700
        stdout, stderr, code = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        stdin = self.tmp_path / f"stdin-{len(self.launches)}.txt"
        canned = self.tmp_path / f"stdout-{len(self.launches)}.txt"
        canned.write_text(stdout, encoding="utf-8")
        launch = {"argv": argv, "cwd": cwd, "env": settings["env"], "stdin_path": stdin,
                  "cwd_files": sorted(path.name for path in cwd.iterdir())}
        launch["read_pages"] = self._read_permission(argv)
        self.launches.append(launch)
        return subprocess.Popen([sys.executable, "-c", _ECHO, str(stdin), str(canned),
                                 stderr.encode().hex(), str(code)], **settings)

    @staticmethod
    def _read_permission(argv):
        """Inspect the file Claude may read while it still exists."""
        if "--allowedTools" not in argv:
            return None
        rule = argv[argv.index("--allowedTools") + 1]
        path = Path(rule[len("Read(/"):-1])
        assert path.is_file() and stat.S_IMODE(path.stat().st_mode) == 0o600
        if path.suffix != ".pdf":
            return {"path": path, "bytes": path.read_bytes()}
        with pypdfium2.PdfDocument(path) as document:
            pages = []
            for index in range(len(document)):
                with closing(document[index]) as page, closing(page.get_textpage()) as text:
                    pages.append(text.get_text_range().strip())
        return {"path": path, "pages": pages}

    def stdin(self, index=0):
        return self.launches[index]["stdin_path"].read_text(encoding="utf-8")


@pytest.fixture
def home(tmp_path):
    path = tmp_path / "home"
    path.mkdir()
    return path


def _transport(tmp_path, home, replies, **options):
    launcher = Launcher(tmp_path, replies)
    sleeps = []
    environ = {"HOME": str(home), "PATH": os.environ.get("PATH", ""), "LANG": "C.UTF-8",
               "ANTHROPIC_API_KEY": "synthetic", "OPENAI_BASE_URL": "synthetic", **options.pop("environ", {})}
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)
    transport = CliTransport(launch=launcher, sleep=sleeps.append, environ=environ, scratch_root=scratch, **options)
    return transport, launcher, sleeps


def _prompt(tmp_path, text="Read the synthetic document and answer in JSON."):
    path = tmp_path / "prompt.md"
    path.write_text(text, encoding="utf-8")
    return path


def _call(transport, tmp_path, *, engine, inputs=None, context=None, parser=llm.parse_quote_visual_verification,
          **options):
    context = context or RecordingContext("transport", tmp_path / "records", "visual_verifier")
    model = CLAUDE_MODEL if engine == "claude" else CODEX_MODEL
    return llm.call_parsed(_prompt(tmp_path), inputs or {}, engine=engine, model=model, effort="high",
                           runner=transport, parser=parser, context=context, **options)


def _records(context_dir):
    index = json.loads((context_dir / "index.json").read_text())
    return [json.loads((context_dir / item["file"]).read_text()) for item in index["attempts"]]


def _visual_context(tmp_path, pdf, pages, complete=True):
    return RecordingContext("transport", tmp_path / "records", "visual_verifier", input_files=(pdf,),
                            visual_pdf=VisualPdfRequest(pdf, pages, complete))


CLAUDE_FLAGS = [
    "--permission-mode", "dontAsk", "--setting-sources", "",
    "--settings", json.dumps({"disableAllHooks": True, "autoMemoryEnabled": False, "switchModelsOnFlag": False,
                              "availableModels": [CLAUDE_MODEL]}, separators=(",", ":")),
    "--disallowedTools", "mcp__*", "--safe-mode", "--disable-slash-commands", "--strict-mcp-config",
    "--mcp-config", '{"mcpServers":{}}', "--no-session-persistence",
]
CLAUDE_HEAD = ["claude", "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
               "--model", CLAUDE_MODEL, "--effort", "high"]
CLAUDE_TAIL = ["--input-format", "text", "--autocompact", "975000"]
CLAUDE_ENV = {
    "CLAUDE_CODE_MAX_RETRIES": "0", "CLAUDE_CODE_NONSTREAMING_TIMEOUT_RETRIES": "0",
    "CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    "DISABLE_AUTOUPDATER": "1", "CLAUDE_CODE_DISABLE_ULTRATHINK": "1",
}
CODEX_ARGV = [
    "codex", "-a", "never", "exec", "--strict-config", "--ignore-user-config", "--ignore-rules", "--ephemeral",
    "--json", "--skip-git-repo-check", "--sandbox", "read-only", "-m", CODEX_MODEL,
    "-c", 'model_reasoning_effort="high"', "--enable", "skip_host_skill_discovery",
    *[arg for feature in (
        "apps", "apps_mcp_path_override", "browser_annotation_api", "browser_use", "browser_use_external",
        "browser_use_full_cdp_access", "code_mode", "code_mode_host", "computer_use", "goals", "hooks",
        "image_generation", "incremental_tools", "incremental_tools_legacy", "js_repl", "mcp_lazy_stdio_startup",
        "memories", "multi_agent", "multi_agent_v2", "plugins", "remote_plugin", "shell_snapshot", "shell_tool",
        "skill_search", "sleep_tool", "tool_suggest", "unbounded_connection_retries", "unified_exec",
        "unified_exec_tty", "view_image") for arg in ("--disable", feature)],
    *[arg for setting in (
        'model_provider="openai"', 'forced_login_method="chatgpt"', 'web_search="disabled"', "mcp_servers={}",
        "model_context_window=500000", "model_auto_compact_token_limit=475000", "project_doc_max_bytes=0",
        "check_for_update_on_startup=false") for arg in ("-c", setting)],
]


def _scratch_is_clean(tmp_path):
    return not any((tmp_path / "scratch").iterdir())


def test_claude_text_route_runs_from_an_empty_private_folder(tmp_path, home):
    transport, launcher, _ = _transport(tmp_path, home, [(claude_success(), "", 0)])
    result = _call(transport, tmp_path, engine="claude")
    assert result.payload == "absent"
    [launch] = launcher.launches
    assert launch["argv"] == [*CLAUDE_HEAD, "--tools", "", *CLAUDE_FLAGS, "--max-turns", "1", *CLAUDE_TAIL]
    assert launch["cwd_files"] == []
    assert launch["env"] == {"HOME": str(home), "PATH": os.environ.get("PATH", ""), "LANG": "C.UTF-8",
                             **CLAUDE_ENV, "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "128000"}
    [record] = _records(tmp_path / "records")
    assert launcher.stdin() == record["full_prompt"]
    assert record["command"] == llm.ENGINE_CONFIGS["claude"].command(record["full_prompt"], model=CLAUDE_MODEL,
                                                                     effort="high")
    transport_facts = record["transport"]
    assert transport_facts["route"] == "text" and transport_facts["argv"] == launch["argv"]
    assert transport_facts["output_token_limit"] == 128_000
    assert transport_facts["env_keys"] == sorted(launch["env"])
    assert transport_facts["provider_check"]["turns"] == 1
    assert _scratch_is_clean(tmp_path) and not launch["cwd"].exists()


def test_claude_page_read_gets_a_scoped_pdf_and_a_rewritten_path(tmp_path, home):
    pdf = synthetic_pdf(tmp_path / "source.pdf", MIXED)
    transport, launcher, _ = _transport(tmp_path, home, [(claude_success(turns=3), "", 0)])
    context = _visual_context(tmp_path, pdf, (3,))
    _call(transport, tmp_path, engine="claude", context=context,
          inputs={"native_source_path": str(pdf), "page": 3})
    [launch] = launcher.launches
    scoped = launch["read_pages"]["path"]
    assert launch["read_pages"]["pages"] == ["", "", "Synthetic page three", ""]
    assert launch["argv"] == [*CLAUDE_HEAD, "--tools", "Read", "--allowedTools", f"Read(/{scoped})", *CLAUDE_FLAGS,
                              "--max-turns", "12", *CLAUDE_TAIL]
    assert launch["cwd_files"] == [] and scoped.parent != launch["cwd"]
    assert launch["env"]["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "32000"
    stdin = launcher.stdin()
    assert str(pdf) not in stdin and str(scoped) in stdin
    [record] = _records(tmp_path / "records")
    assert stdin == record["full_prompt"].replace(str(pdf), str(scoped))
    assert str(pdf) in record["full_prompt"]
    facts = record["transport"]
    assert facts["route"] == "scoped_pdf" and facts["attached_pages"] == [3]
    assert f"Read(/{cli_transport.CALL_DIR_PLACEHOLDER}/files/document.pdf)" in facts["argv"]
    assert len(facts["scoped_pdf_sha256"]) == 64
    assert record["visual_pdf"]["transport"] == "scoped_pdf"
    assert record["visual_pdf"]["attached_pages"] == [3]
    assert list(record["input_file_hashes"]) == [str(pdf.resolve())]
    assert _scratch_is_clean(tmp_path)


def test_incomplete_page_scope_uses_the_text_route(tmp_path, home):
    pdf = synthetic_pdf(tmp_path / "source.pdf", MIXED)
    transport, launcher, _ = _transport(tmp_path, home, [(claude_success(), "", 0)])
    _call(transport, tmp_path, engine="claude", context=_visual_context(tmp_path, pdf, (3,), complete=False),
          inputs={"native_source_path": str(pdf)})
    assert launcher.launches[0]["argv"][launcher.launches[0]["argv"].index("--tools") + 1] == ""
    [record] = _records(tmp_path / "records")
    assert record["transport"]["route"] == "text"
    assert record["visual_pdf"]["transport"] == "pdf_path" and record["visual_pdf"]["attached_pages"] == []


def test_codex_page_read_gets_labelled_page_images_in_its_folder(tmp_path, home):
    pdf = synthetic_pdf(tmp_path / "source.pdf", MIXED)
    transport, launcher, _ = _transport(tmp_path, home, [(codex_success(), "", 0)])
    _call(transport, tmp_path, engine="codex", context=_visual_context(tmp_path, pdf, (1, 3)),
          inputs={"native_source_path": str(pdf)})
    [launch] = launcher.launches
    names = ["physical-page-0001.png", "physical-page-0003.png"]
    assert launch["argv"] == [*CODEX_ARGV, "--image", names[0], "--image", names[1], "--", "-"]
    assert launch["cwd_files"] == names
    assert launch["env"] == {"HOME": str(home), "PATH": os.environ.get("PATH", ""), "LANG": "C.UTF-8"}
    [record] = _records(tmp_path / "records")
    notice = ("The only PDF material available is the attached page images, in order. "
              "Physical PDF page numbers are 1, 3. Each image is labelled at the top. "
              "Use these physical page numbers as locators. Read the attachments directly.\n\n")
    assert launcher.stdin() == notice + record["full_prompt"].replace(str(pdf), "the attached rendered physical pages")
    facts = record["transport"]
    assert facts["route"] == "page_images" and facts["attached_pages"] == [1, 3]
    assert [(image["name"], image["page"]) for image in facts["images"]] == list(zip(names, [1, 3]))
    assert all(len(image["sha256"]) == 64 and image["bytes"] > 0 and max(image["width"], image["height"]) <= 2048
               for image in facts["images"])
    assert record["visual_pdf"]["transport"] == "page_images"
    assert list(record["input_file_hashes"]) == [str(pdf.resolve())]
    assert facts["output_token_limit"] is None
    assert _scratch_is_clean(tmp_path)


def test_codex_text_route_has_no_images(tmp_path, home):
    transport, launcher, _ = _transport(tmp_path, home, [(codex_success(), "", 0)])
    _call(transport, tmp_path, engine="codex")
    assert launcher.launches[0]["argv"] == [*CODEX_ARGV, "--", "-"]
    assert launcher.launches[0]["cwd_files"] == []


@pytest.mark.parametrize("location", ["home", "codex_home"])
@pytest.mark.parametrize("name", ["AGENTS.md", "AGENTS.override.md"])
def test_codex_refuses_global_instructions(tmp_path, home, location, name):
    folder = home / ".codex" if location == "home" else tmp_path / "codex-home"
    folder.mkdir()
    (folder / name).write_text("Synthetic instruction")
    reserved = []
    transport, launcher, _ = _transport(tmp_path, home, [(codex_success(), "", 0)],
                                        environ={"CODEX_HOME": str(tmp_path / "codex-home")})
    context = RecordingContext("transport", tmp_path / "records", "analyze",
                               reserve_attempt=lambda context, record: reserved.append(record))
    with pytest.raises(cli_transport.TransportStop, match="global instructions") as error:
        _call(transport, tmp_path, engine="codex", context=context)
    assert isinstance(error.value, RecordingError)
    assert launcher.launches == [] and reserved == []
    (folder / name).write_text("")
    _call(transport, tmp_path, engine="codex")
    assert len(launcher.launches) == 1


def test_summary_digest_reads_a_private_copy_of_the_whole_document(tmp_path, home):
    document = tmp_path / "outlook.md"
    document.write_text("# Synthetic outlook\n\nWe are overweight synthetic equities.\n", encoding="utf-8")
    transport, launcher, _ = _transport(tmp_path, home, [(claude_success('{"ok": true}', turns=2), "", 0)])
    context = RecordingContext("transport", tmp_path / "records", "digest", input_files=(document,),
                               document_read=document)
    _call(transport, tmp_path, engine="claude", context=context, parser=json.loads,
          inputs={"native_source_path": str(document.resolve())})
    [launch] = launcher.launches
    copy = launch["read_pages"]["path"]
    assert launch["read_pages"]["bytes"] == document.read_bytes()
    assert launch["argv"] == [*CLAUDE_HEAD, "--tools", "Read", "--allowedTools", f"Read(/{copy})", *CLAUDE_FLAGS,
                              "--max-turns", "12", *CLAUDE_TAIL]
    assert launch["env"]["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "32000"
    assert str(document.resolve()) not in launcher.stdin() and str(copy) in launcher.stdin()
    [record] = _records(tmp_path / "records")
    assert record["transport"]["route"] == "document_read"
    assert _scratch_is_clean(tmp_path)


def test_a_document_changed_after_its_hash_was_recorded_stops_before_launch(tmp_path, home):
    document = tmp_path / "outlook.md"
    document.write_text("# Synthetic outlook\n\nWe are overweight synthetic equities.\n", encoding="utf-8")
    transport, launcher, _ = _transport(tmp_path, home, [(claude_success('{"ok": true}'), "", 0)])

    def reserve(context, record):
        document.write_text("# Synthetic outlook\n\nWe are underweight synthetic equities.\n", encoding="utf-8")
        return lambda path, record: None

    context = RecordingContext("transport", tmp_path / "records", "digest", input_files=(document,),
                               document_read=document, reserve_attempt=reserve)
    with pytest.raises(cli_transport.TransportStop, match="document changed after its hash was recorded"):
        _call(transport, tmp_path, engine="claude", context=context, parser=json.loads,
              inputs={"native_source_path": str(document.resolve())})
    assert launcher.launches == []
    [record] = _records(tmp_path / "records")
    assert record["status"] == "runner_error"
    assert _scratch_is_clean(tmp_path)


def test_summary_calls_request_the_document_read_and_three_rate_limit_retries(tmp_path, monkeypatch):
    from tests.unit.test_stage_recording import _invoke

    calls = []

    def capture(*args, **kwargs):
        calls.append(kwargs)
        raise RuntimeError("stop after capture")

    monkeypatch.setattr(summarize.llm, "call_parsed", capture)
    for stage in ("digest", "firm_page"):
        context = RecordingContext("transport", tmp_path / "records", stage)
        with pytest.raises(RuntimeError, match="stop after capture"):
            _invoke(stage, tmp_path / stage, lambda *args: None, context)
    digest, firm_page = calls
    assert digest["rate_limit_retries"] == firm_page["rate_limit_retries"] == summarize.SUMMARY_RATE_LIMIT_RETRIES == 3
    assert digest["rate_limit_restarts"] is firm_page["rate_limit_restarts"] is True
    assert digest["context"].document_read is not None
    assert digest["context"].document_read in digest["context"].input_files
    assert firm_page["context"].document_read is None


# Provider output checks ---------------------------------------------------------


@pytest.mark.parametrize("stdout, message", [
    (claude_success(stop="max_tokens"), "truncated"),
    (claude_success(model="claude-opus-5-5"), "approved model"),
    (claude_success(turns=2), "turn count"),
    (claude_success(output_tokens=128_001), "output tokens"),
    (claude_success(extra=({"type": "system", "subtype": "compact_boundary"},)), "compacted"),
])
def test_claude_output_check_failures_are_engine_errors(tmp_path, home, stdout, message):
    transport, launcher, _ = _transport(tmp_path, home, [(stdout, "", 0)])
    with pytest.raises(RuntimeError, match=message) as error:
        _call(transport, tmp_path, engine="claude")
    assert len(launcher.launches) == 1  # no repair
    [record] = _records(tmp_path / "records")
    assert record["status"] == "engine_error" and message in record["provider_check_error"]


def _item(kind, **fields):
    return {"type": "item.completed", "item": {"id": kind, "type": kind, **fields}}


UNDER_DEVELOPMENT_TEXT = (
    "Under-development features enabled: skip_host_skill_discovery. Under-development features are incomplete "
    "and may behave unpredictably. To suppress this warning, set `suppress_unstable_features_warning = true` "
    "in /synthetic-home/.codex/config.toml.")
CODE_MODE_TEXT = ("Code Mode is unavailable because code-mode host is disabled. Code mode will fail closed; "
                  "enable `features.code_mode_host` and install `codex-code-mode-host`.")
UNDER_DEVELOPMENT = _item("error", message=UNDER_DEVELOPMENT_TEXT)
CODE_MODE = _item("error", message=CODE_MODE_TEXT)


@pytest.mark.parametrize("stdout, stderr, message", [
    (codex_success(items=(_item("command_execution", command="ls"),)), "", "tool"),
    (codex_success(notices=(UNDER_DEVELOPMENT, UNDER_DEVELOPMENT)), "", "startup"),
    (codex_success(notices=(_item("error", message="Unexpected startup warning."),)), "", "startup"),
    (codex_success(notices=(_item("error", message=CODE_MODE_TEXT + " Synthetic extra text."),)), "", "startup"),
    (codex_success(notices=(_item("error", message=CODE_MODE_TEXT[:-1]),)), "", "startup"),
    (codex_success(notices=(_item("error", message=CODE_MODE_TEXT.split(" Code mode will")[0]),)), "", "startup"),
    (codex_success(notices=(_item("error", message=UNDER_DEVELOPMENT_TEXT + " Synthetic extra text."),)), "",
     "startup"),
    (codex_success(notices=(_item("error", message=UNDER_DEVELOPMENT_TEXT.replace(
        "/synthetic-home/.codex/config.toml", "/synthetic-home/.codex/other.toml")),)), "", "startup"),
    (codex_success(usage={"output_tokens": 128_000}), "", "output reserve"),
    (codex_success(), "falling back to another model", "fallback"),
    (codex_success("  "), "", "empty answer"),
    (_lines({"type": "thread.started"}, {"type": "turn.started", "model": "gpt-5.5"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": ANSWER}},
            {"type": "turn.completed", "usage": {}}), "", "different model"),
])
def test_codex_output_check_failures_are_engine_errors(tmp_path, home, stdout, stderr, message):
    transport, _, _ = _transport(tmp_path, home, [(stdout, stderr, 0)])
    with pytest.raises(RuntimeError, match=message):
        _call(transport, tmp_path, engine="codex")
    [record] = _records(tmp_path / "records")
    assert record["status"] == "engine_error"


def test_code_mode_notice_is_the_exact_approved_message():
    assert hashlib.sha256(CODE_MODE_TEXT.encode()).hexdigest() == (
        "098e801ebc95c9c7312a945849442846324dcf639365a297313248993822711b")
    assert cli_transport.CODEX_STARTUP_NOTICES[1].fullmatch(CODE_MODE_TEXT)


def test_codex_accepts_each_startup_notice_once_and_zero_usage_is_unknown(tmp_path, home):
    stdout = codex_success(notices=(UNDER_DEVELOPMENT, CODE_MODE), usage={"input_tokens": 0, "output_tokens": 0})
    transport, _, _ = _transport(tmp_path, home, [(stdout, "", 0)])
    assert _call(transport, tmp_path, engine="codex").payload == "absent"
    [record] = _records(tmp_path / "records")
    assert record["transport"]["provider_check"]["startup_notices"] == 2
    assert record["usage"] is None and "unknown" in record["usage_reason"]
    assert record["raw_provider_usage"] == {"input_tokens": 0, "output_tokens": 0}


# Request-size guards ---------------------------------------------------------------


def _reserving_context(tmp_path, stage="analyze", **fields):
    reserved = []

    def reserve(context, record):
        reserved.append(record["attempt"])
        return lambda path, record: None

    return RecordingContext("transport", tmp_path / "records", stage, reserve_attempt=reserve, **fields), reserved


@pytest.mark.parametrize("engine, inputs, template_vars, error, message", [
    ("claude", {"text": "x" * 840_001}, None, cli_transport.CallRejected, "stdin byte limit"),
    ("claude", {"text": "x" * 810_000}, None, cli_transport.CallRejected, "context screen"),
    ("codex", {"text": "x" * 400_000}, None, cli_transport.CallRejected, "Codex prompt"),
    ("claude", {}, {"memory": "m" * 96_001}, cli_transport.CallRejected, "ledger"),
    ("claude", {"candidates": [{"index": index} for index in range(385)]}, None, cli_transport.TransportStop,
     "384 candidates"),
    ("claude", {"candidates": [{"index": 1}, {"index": 0}]}, None, cli_transport.TransportStop, "out of order"),
])
def test_size_guards_fail_before_reservation_and_launch(tmp_path, home, engine, inputs, template_vars, error, message):
    transport, launcher, _ = _transport(tmp_path, home, [(claude_success(), "", 0)])
    context, reserved = _reserving_context(tmp_path, stage="checker")
    with pytest.raises(error, match=message):
        llm.call_parsed(_prompt(tmp_path), inputs, engine=engine, model=CLAUDE_MODEL if engine == "claude" else CODEX_MODEL,
                        effort="high", runner=transport, parser=json.loads, context=context,
                        template_vars=template_vars)
    assert reserved == [] and launcher.launches == []
    assert not (tmp_path / "records" / "index.json").exists()


def test_codex_page_limit_is_a_call_failure(tmp_path, home):
    pdf = synthetic_pdf(tmp_path / "source.pdf", MIXED * 2)
    transport, launcher, _ = _transport(tmp_path, home, [(codex_success(), "", 0)])
    with pytest.raises(cli_transport.CallRejected, match="5 pages"):
        _call(transport, tmp_path, engine="codex", context=_visual_context(tmp_path, pdf, (1, 2, 3, 4, 5, 6)),
              inputs={"native_source_path": str(pdf)})
    assert launcher.launches == []


def test_oversized_repair_payload_stops_the_unit(tmp_path, home):
    huge = "y" * 300_001
    transport, launcher, _ = _transport(tmp_path, home, [(claude_success(huge), "", 0)])
    context, reserved = _reserving_context(tmp_path)
    with pytest.raises(cli_transport.TransportStop, match="repair"):
        _call(transport, tmp_path, engine="claude", context=context, parser=json.loads)
    assert reserved == [1] and len(launcher.launches) == 1
    assert [record["status"] for record in _records(tmp_path / "records")] == ["parse_error"]


def test_scoped_pdf_outside_the_document_is_a_call_failure_after_reservation(tmp_path, home):
    pdf = synthetic_pdf(tmp_path / "source.pdf", MIXED)
    transport, launcher, _ = _transport(tmp_path, home, [(claude_success(), "", 0)])
    context, reserved = _reserving_context(tmp_path, input_files=(pdf,), visual_pdf=VisualPdfRequest(pdf, (9,), True))
    with pytest.raises(cli_transport.CallRejected, match="outside"):
        _call(transport, tmp_path, engine="claude", context=context, inputs={"native_source_path": str(pdf)})
    assert reserved == [1] and launcher.launches == []
    [record] = _records(tmp_path / "records")
    assert record["status"] == "runner_error" and record["transport"]["route"] == "scoped_pdf"
    assert _scratch_is_clean(tmp_path)


# Rate limits ---------------------------------------------------------------------


def test_rate_limited_call_waits_and_retries_once_with_both_attempts_recorded(tmp_path, home):
    limited = (_lines({"type": "result", "is_error": True, "result": "You've hit your limit"}),
               "HTTP 429 Too Many Requests; retry-after: 7", 1)
    transport, launcher, sleeps = _transport(tmp_path, home, [limited, (claude_success(), "", 0)])
    context, reserved = _reserving_context(tmp_path)
    result = _call(transport, tmp_path, engine="claude", context=context)
    assert result.payload == "absent" and result.attempts == 2
    assert sleeps == [7] and reserved == [1, 2] and len(launcher.launches) == 2
    assert launcher.stdin(0) == launcher.stdin(1)
    first, second = _records(tmp_path / "records")
    assert (first["status"], first["rate_limit_wait_seconds"]) == ("rate_limited", 7)
    assert second["status"] == "success" and second["full_prompt"] == first["full_prompt"]


def test_second_rate_limit_fails_the_call(tmp_path, home):
    limited = ("", "rate_limit_error: synthetic", 1)
    transport, _, sleeps = _transport(tmp_path, home, [limited])
    context, reserved = _reserving_context(tmp_path)
    with pytest.raises(RuntimeError, match="terminal result") as error:
        _call(transport, tmp_path, engine="claude", context=context)
    assert sleeps == [60] and reserved == [1, 2]
    statuses = [(record["status"], record["rate_limit_wait_seconds"]) for record in _records(tmp_path / "records")]
    assert statuses == [("rate_limited", 60), ("engine_error", None)]
    assert len(error.value.record_paths) == 2


def test_rate_limit_retries_are_configurable_and_never_read_model_prose(tmp_path):
    sleeps, calls = [], []

    def runner(command, prompt):
        calls.append(prompt)
        if len(calls) <= 3:
            raise cli_transport.RateLimited("synthetic limit", 0)
        return subprocess.CompletedProcess(command, 1, "the model wrote: rate limit 429", "")

    context = RecordingContext("transport", tmp_path / "records", "checker")
    with pytest.raises(RuntimeError, match="non-zero"):
        llm.call_parsed(_prompt(tmp_path), {}, engine="claude", model=CLAUDE_MODEL, runner=runner,
                        parser=json.loads, context=context, rate_limit_retries=3, max_repair_attempts=3,
                        sleep=sleeps.append)
    assert sleeps == [1, 1, 1] and len(calls) == 4
    assert [record["status"] for record in _records(tmp_path / "records")] == [
        "rate_limited", "rate_limited", "rate_limited", "engine_error"]


def _limited_then(*outcomes):
    """Rate limit first, then answer with each stdout in turn; keep the prompts."""
    prompts = []

    def runner(command, prompt):
        prompts.append(prompt)
        if len(prompts) == 1 or outcomes[len(prompts) - 2] is None:
            raise cli_transport.RateLimited("synthetic limit", 4)
        return subprocess.CompletedProcess(command, 0, outcomes[len(prompts) - 2], "")

    runner.prompts = prompts
    return runner


def test_rate_limit_retries_share_the_attempt_budget(tmp_path):
    sleeps = []
    runner = _limited_then(None, None, None)
    context, reserved = _reserving_context(tmp_path)
    with pytest.raises(cli_transport.RateLimited):
        llm.call_parsed(_prompt(tmp_path), {}, engine="claude", model=CLAUDE_MODEL, runner=runner,
                        parser=json.loads, context=context, rate_limit_retries=3, sleep=sleeps.append)
    assert len(runner.prompts) == 3 and len(set(runner.prompts)) == 1 and sleeps == [4, 4]
    assert reserved == [1, 2, 3]
    statuses = [(record["status"], record["rate_limit_wait_seconds"]) for record in _records(tmp_path / "records")]
    assert statuses == [("rate_limited", 4), ("rate_limited", 4), ("runner_error", None)]


def test_rate_limit_then_two_incomplete_responses_fail_after_three_attempts(tmp_path):
    sleeps = []
    runner = _limited_then("not json", "still not json", "{}")
    context, reserved = _reserving_context(tmp_path)
    with pytest.raises(llm.LLMParseError) as error:
        llm.call_parsed(_prompt(tmp_path), {}, engine="claude", model=CLAUDE_MODEL, runner=runner,
                        parser=json.loads, context=context, sleep=sleeps.append)
    assert len(runner.prompts) == 3 and reserved == [1, 2, 3] and sleeps == [4]
    assert runner.prompts[0] == runner.prompts[1] != runner.prompts[2]
    assert [record["status"] for record in _records(tmp_path / "records")] == [
        "rate_limited", "parse_error", "parse_error"]
    assert len(error.value.record_paths) == 3


def test_a_call_without_repairs_is_never_retried_after_a_rate_limit(tmp_path):
    runner = _limited_then("{}")
    context = RecordingContext("transport", tmp_path / "records", "reconcile_near_leaf")
    with pytest.raises(cli_transport.RateLimited):
        llm.call_parsed(_prompt(tmp_path), {}, engine="claude", model=CLAUDE_MODEL, runner=runner,
                        parser=json.loads, context=context, max_repair_attempts=0, sleep=pytest.fail)
    assert len(runner.prompts) == 1
    [record] = _records(tmp_path / "records")
    assert (record["status"], record["rate_limit_wait_seconds"]) == ("runner_error", None)


def test_a_rate_limited_repair_retries_from_the_initial_prompt_in_the_shared_budget(tmp_path):
    prompts = []

    def runner(command, prompt):
        prompts.append(prompt)
        if len(prompts) == 2:
            raise cli_transport.RateLimited("synthetic limit", 2)
        return subprocess.CompletedProcess(command, 0, "not json" if len(prompts) == 1 else "{}", "")

    context = RecordingContext("transport", tmp_path / "records", "checker")
    result = llm.call_parsed(_prompt(tmp_path), {}, engine="claude", model=CLAUDE_MODEL, runner=runner,
                             parser=json.loads, context=context, sleep=lambda _: None)
    assert result.attempts == 3 and prompts[0] == prompts[2] != prompts[1]
    records = _records(tmp_path / "records")
    assert [record["status"] for record in records] == ["parse_error", "rate_limited", "success"]
    assert records[2]["full_prompt"] == records[0]["full_prompt"]


def test_a_rate_limited_repair_does_not_extend_the_attempt_budget(tmp_path):
    prompts = []
    answers = ["not json", None, "still not json"]

    def runner(command, prompt):
        prompts.append(prompt)
        answer = answers[len(prompts) - 1]
        if answer is None:
            raise cli_transport.RateLimited("synthetic limit", 2)
        return subprocess.CompletedProcess(command, 0, answer, "")

    context = RecordingContext("transport", tmp_path / "records", "checker")
    with pytest.raises(llm.LLMParseError):
        llm.call_parsed(_prompt(tmp_path), {}, engine="claude", model=CLAUDE_MODEL, runner=runner,
                        parser=json.loads, context=context, sleep=lambda _: None)
    assert len(prompts) == 3 and prompts[0] == prompts[2] != prompts[1]
    assert [record["status"] for record in _records(tmp_path / "records")] == [
        "parse_error", "rate_limited", "parse_error"]


def test_summary_rate_limits_restart_the_call_with_a_fresh_repair_budget(tmp_path):
    prompts, sleeps = [], []
    answers = ["not json", None, "not json", "not json", None, None, "{}"]

    def runner(command, prompt):
        prompts.append(prompt)
        answer = answers[len(prompts) - 1]
        if answer is None:
            raise cli_transport.RateLimited("synthetic limit", 3)
        return subprocess.CompletedProcess(command, 0, answer, "")

    context, reserved = _reserving_context(tmp_path)
    result = llm.call_parsed(_prompt(tmp_path), {}, engine="claude", model=CLAUDE_MODEL, runner=runner,
                             parser=json.loads, context=context, sleep=sleeps.append,
                             rate_limit_retries=summarize.SUMMARY_RATE_LIMIT_RETRIES,
                             rate_limit_restarts=summarize.SUMMARY_RATE_LIMIT_RESTARTS)
    assert result.attempts == 7 and reserved == list(range(1, 8)) and sleeps == [3, 3, 3]
    # Every restart sends the initial prompt again; repairs follow parse errors.
    initial = prompts[0]
    assert [prompt == initial for prompt in prompts] == [True, False, True, False, False, True, True]
    assert [record["status"] for record in _records(tmp_path / "records")] == [
        "parse_error", "rate_limited", "parse_error", "parse_error", "rate_limited", "rate_limited", "success"]


def test_summary_rate_limits_stop_after_three_restarts_without_a_final_wait(tmp_path):
    sleeps, calls = [], []

    def runner(command, prompt):
        calls.append(prompt)
        raise cli_transport.RateLimited("synthetic limit", 5)

    context = RecordingContext("transport", tmp_path / "records", "digest")
    with pytest.raises(cli_transport.RateLimited):
        llm.call_parsed(_prompt(tmp_path), {}, engine="claude", model=CLAUDE_MODEL, runner=runner,
                        parser=json.loads, context=context, sleep=sleeps.append, max_repair_attempts=0,
                        rate_limit_retries=summarize.SUMMARY_RATE_LIMIT_RETRIES,
                        rate_limit_restarts=summarize.SUMMARY_RATE_LIMIT_RESTARTS)
    assert len(calls) == 4 and sleeps == [5, 5, 5]
    assert [record["status"] for record in _records(tmp_path / "records")] == [
        "rate_limited", "rate_limited", "rate_limited", "runner_error"]


def test_no_rate_limit_retry_when_disabled(tmp_path):
    def runner(command, prompt):
        raise cli_transport.RateLimited("synthetic limit", 5)

    context = RecordingContext("transport", tmp_path / "records", "visual_verifier")
    with pytest.raises(cli_transport.RateLimited):
        llm.call_parsed(_prompt(tmp_path), {}, engine="claude", model=CLAUDE_MODEL, runner=runner,
                        parser=json.loads, context=context, rate_limit_retries=0, sleep=pytest.fail)
    [record] = _records(tmp_path / "records")
    assert (record["status"], record["rate_limit_wait_seconds"]) == ("runner_error", None)


@pytest.mark.parametrize("stdout, stderr, expected", [
    ("", "Error: 429", 60),
    ("", "usage limit reached, Retry-After: 0", 1),
    (_lines({"type": "turn.failed", "error": {"message": "Too Many Requests", "retry_after": 30}}), "", 30),
    (_lines({"type": "item.completed", "item": {"type": "agent_message", "text": "rate limit"}}), "", None),
    ("plain model prose about a rate limit", "", None),
    # Numbers in fields that are not error strings or status fields never match.
    (_lines({"type": "result", "is_error": True, "result": "Synthetic failure", "duration_ms": 429,
             "num_turns": 429, "usage": {"output_tokens": 429}}), "", None),
    (_lines({"type": "turn.failed", "error": {"message": "Synthetic failure", "elapsed": 429},
             "usage": {"input_tokens": 429}}), "", None),
    (_lines({"type": "error", "message": "Synthetic failure", "request_id": "req-429"}), "", None),
    # Error strings and explicit status fields do.
    (_lines({"type": "result", "is_error": True, "result": "API Error: 429 synthetic"}), "", 60),
    (_lines({"type": "error", "message": "Synthetic failure", "status": 429}), "", 60),
    (_lines({"type": "turn.failed", "error": {"message": "Synthetic failure", "status_code": 429,
                                               "retry_after": 12}}), "", 12),
    # Rate-limit wording counts in any field of an error event, keys included.
    (_lines({"type": "error", "error": {"type": "rate_limit_error"}}), "", 60),
    (_lines({"type": "turn.failed", "code": "usage_limit_reached"}), "", 60),
    (_lines({"type": "result", "is_error": True, "result": "Synthetic failure", "api_error_status": 429}), "", 60),
    (_lines({"type": "result", "is_error": True, "result": "Synthetic failure", "duration_ms": 429}), "", None),
    (_lines({"type": "item.completed", "item": {"type": "agent_message", "text": "rate limit 429"}}), "", None),
])
def test_rate_limit_detection_reads_diagnostics_only(stdout, stderr, expected):
    assert cli_transport.rate_limit_delay(stdout, stderr) == expected


# Page scopes, input hashes and paths ---------------------------------------------------


def test_claude_page_read_attaches_unsorted_pages_in_ascending_order(tmp_path, home):
    pdf = synthetic_pdf(tmp_path / "source.pdf", MIXED)
    transport, launcher, _ = _transport(tmp_path, home, [(claude_success(turns=2), "", 0)])
    _call(transport, tmp_path, engine="claude", context=_visual_context(tmp_path, pdf, (3, 1)),
          inputs={"native_source_path": str(pdf)})
    [launch] = launcher.launches
    assert launch["read_pages"]["pages"] == ["Synthetic page one", "", "Synthetic page three", ""]
    [record] = _records(tmp_path / "records")
    facts = record["transport"]
    assert facts["requested_pages"] == [3, 1] and facts["attached_pages"] == [1, 3]
    assert record["visual_pdf"]["requested_pages"] == [3, 1] and record["visual_pdf"]["attached_pages"] == [1, 3]
    assert facts["render_libraries"] == page_render.library_versions()


def test_codex_page_read_attaches_unsorted_repeated_pages_once_in_order(tmp_path, home):
    pdf = synthetic_pdf(tmp_path / "source.pdf", MIXED)
    transport, launcher, _ = _transport(tmp_path, home, [(codex_success(), "", 0)])
    _call(transport, tmp_path, engine="codex", context=_visual_context(tmp_path, pdf, (3, 1, 3)),
          inputs={"native_source_path": str(pdf)})
    [launch] = launcher.launches
    assert launch["cwd_files"] == ["physical-page-0001.png", "physical-page-0003.png"]
    assert "Physical PDF page numbers are 1, 3." in launcher.stdin()
    facts = _records(tmp_path / "records")[0]["transport"]
    assert facts["requested_pages"] == [3, 1, 3] and facts["attached_pages"] == [1, 3]
    assert [image["page"] for image in facts["images"]] == [1, 3]
    assert facts["render_libraries"] == page_render.library_versions()


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_a_pdf_changed_after_its_hash_was_recorded_stops_before_launch(tmp_path, home, engine):
    pdf = synthetic_pdf(tmp_path / "source.pdf", MIXED)
    reply = claude_success() if engine == "claude" else codex_success()
    transport, launcher, _ = _transport(tmp_path, home, [(reply, "", 0)])

    def reserve(context, record):
        synthetic_pdf(pdf, list(reversed(MIXED)))  # changed between recording and launch
        return lambda path, record: None

    context = RecordingContext("transport", tmp_path / "records", "visual_verifier", input_files=(pdf,),
                               visual_pdf=VisualPdfRequest(pdf, (1,), True), reserve_attempt=reserve)
    with pytest.raises(cli_transport.TransportStop, match="changed after the call recorded its hash"):
        _call(transport, tmp_path, engine=engine, context=context, inputs={"native_source_path": str(pdf)})
    assert launcher.launches == []
    [record] = _records(tmp_path / "records")
    assert record["status"] == "runner_error" and record["transport"]["requested_pages"] == [1]
    assert _scratch_is_clean(tmp_path)


def test_rewrite_path_replaces_relative_and_absolute_forms_once(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "doc.pdf").write_bytes(b"synthetic")
    replacement = "/call/files/doc.pdf"  # contains the short relative name
    absolute = str(tmp_path / "doc.pdf")
    prompt = f"Read doc.pdf. Absolute: {absolute}. JSON: {json.dumps({'path': absolute})}"
    rewritten = cli_transport.rewrite_path(prompt, Path("doc.pdf"), replacement)
    assert rewritten == (f"Read {replacement}. Absolute: {replacement}. "
                         f"JSON: {json.dumps({'path': replacement})}")


def test_rewrite_path_replaces_json_escaped_and_linked_forms(tmp_path):
    folder = tmp_path / 'synthetic "quoted" folder'
    folder.mkdir()
    original = folder / "doc.pdf"
    original.write_bytes(b"synthetic")
    link = tmp_path / "linked"
    link.symlink_to(folder)
    linked = link / "doc.pdf"
    replacement = "/call/files/document.pdf"
    prompt = f"Raw: {linked}. Resolved: {original}. JSON: {json.dumps({'path': str(original)})}"
    rewritten = cli_transport.rewrite_path(prompt, linked, replacement)
    assert rewritten == (f"Raw: {replacement}. Resolved: {replacement}. "
                         f"JSON: {json.dumps({'path': replacement})}")
    with pytest.raises(cli_transport.TransportStop, match="does not name"):
        cli_transport.rewrite_path("no path here", linked, replacement)


def test_scratch_folder_is_resolved_through_a_symlink(tmp_path, home):
    pdf = synthetic_pdf(tmp_path / "source.pdf", MIXED)
    real = tmp_path / "real-scratch"
    real.mkdir()
    (tmp_path / "linked-scratch").symlink_to(real)
    launcher = Launcher(tmp_path, [(claude_success(turns=2), "", 0)])
    transport = CliTransport(launch=launcher, sleep=lambda _: None, scratch_root=tmp_path / "linked-scratch",
                             environ={"HOME": str(home), "PATH": os.environ.get("PATH", "")})
    _call(transport, tmp_path, engine="claude", context=_visual_context(tmp_path, pdf, (2,)),
          inputs={"native_source_path": str(pdf)})
    [launch] = launcher.launches
    scoped = launch["read_pages"]["path"]
    assert scoped.is_relative_to(real.resolve()) and str(scoped) == os.path.realpath(scoped)
    assert str(scoped) in launcher.stdin()
    [record] = _records(tmp_path / "records")
    assert f"Read(/{cli_transport.CALL_DIR_PLACEHOLDER}/files/document.pdf)" in record["transport"]["argv"]
    assert not any(real.iterdir())


# Whole-document reads -----------------------------------------------------------------


def _document_context(tmp_path, document, **fields):
    return RecordingContext("transport", tmp_path / "records", "digest", input_files=(document,),
                            document_read=document, **fields)


def _padded_pdf(path, size):
    synthetic_pdf(path, MIXED)
    with path.open("ab") as handle:
        handle.write(b"%" + b"0" * (size - path.stat().st_size - 2) + b"\n")
    return path


def test_document_read_counts_the_document_toward_the_context_screen_only(tmp_path, home):
    document = _padded_pdf(tmp_path / "outlook.pdf", 600_000)
    transport, launcher, _ = _transport(tmp_path, home, [(claude_success('{"ok": true}', turns=2), "", 0)])
    _call(transport, tmp_path, engine="claude", context=_document_context(tmp_path, document), parser=json.loads,
          inputs={"native_source_path": str(document.resolve())})
    size = _records(tmp_path / "records")[0]["transport"]["request_size"]
    assert size["document_bytes"] == 600_000 and size["stdin_bytes"] == len(launcher.stdin().encode())
    assert size["estimated_context_upper"] == size["stdin_bytes"] + 600_000 + 40_000 + 32_000


def test_codex_receives_the_validated_codex_home(tmp_path, home):
    folder = tmp_path / "codex-home"
    folder.mkdir()
    transport, _, _ = _transport(tmp_path, home, [(codex_success(), "", 0)], environ={"CODEX_HOME": str(folder)})
    assert transport._environment("codex", "text")["CODEX_HOME"] == str(folder)
    assert "CODEX_HOME" not in transport._environment("claude", "text")


def test_a_document_read_near_the_threshold_uses_the_read_reserve():
    limit = (transport_inputs.CLAUDE_COMPACTION - transport_inputs.HEADROOM_TOKENS
             - transport_inputs.READ_OUTPUT_TOKENS)
    transport_inputs.claude_size(1_000, 0, document_bytes=limit - 1_001)
    with pytest.raises(cli_transport.CallRejected, match="context screen"):
        transport_inputs.claude_size(1_000, 0, document_bytes=limit - 1_000)


def test_a_multi_megabyte_document_read_fails_the_context_screen_before_reservation(tmp_path, home):
    document = _padded_pdf(tmp_path / "outlook.pdf", 3_500_000)
    transport, launcher, _ = _transport(tmp_path, home, [(claude_success(), "", 0)])
    reserved = []
    context = _document_context(tmp_path, document, reserve_attempt=lambda context, record: reserved.append(1))
    with pytest.raises(cli_transport.CallRejected, match="context screen"):
        _call(transport, tmp_path, engine="claude", context=context, parser=json.loads,
              inputs={"native_source_path": str(document.resolve())})
    assert reserved == [] and launcher.launches == []


def test_a_missing_document_is_an_explicit_transport_stop(tmp_path, home):
    document = tmp_path / "outlook.md"
    document.write_text("# Synthetic outlook\n", encoding="utf-8")
    transport, launcher, _ = _transport(tmp_path, home, [(claude_success(), "", 0)])
    request = cli_transport.TransportRequest(
        engine="claude", model=CLAUDE_MODEL, effort="high", command=("claude", "-p", "x"),
        prompt=f"Read {tmp_path / 'absent.md'}", stage="digest", document_read=tmp_path / "absent.md")
    with pytest.raises(cli_transport.TransportStop, match="unavailable"):
        transport.check_request(request)

    def reserve(context, record):
        document.unlink()  # removed after the call recorded it
        return lambda path, record: None

    with pytest.raises(cli_transport.TransportStop, match="document to read is unavailable"):
        _call(transport, tmp_path, engine="claude", context=_document_context(tmp_path, document,
                                                                              reserve_attempt=reserve),
              parser=json.loads, inputs={"native_source_path": str(document.resolve())})
    assert launcher.launches == [] and _scratch_is_clean(tmp_path)


# Interrupts and fixed limits -------------------------------------------------------------


def test_an_interrupt_mid_call_records_the_transport_facts_and_partial_streams(tmp_path, home, monkeypatch):
    def interrupted_exchange(process, payload, watchdog, stdout, stderr):
        stdout.extend(b'{"type": "system", "subtype": "init"}\n')
        stderr.extend(b"synthetic partial diagnostics")
        raise KeyboardInterrupt

    monkeypatch.setattr(cli_transport.llm_watchdog, "_exchange", interrupted_exchange)
    transport, launcher, _ = _transport(tmp_path, home, [(claude_success(), "", 0)])
    completed = []

    def reserve(context, record):
        return lambda path, record: completed.append(record["status"])

    context = RecordingContext("transport", tmp_path / "records", "analyze", reserve_attempt=reserve)
    with pytest.raises(KeyboardInterrupt):
        _call(transport, tmp_path, engine="claude", context=context)
    assert len(launcher.launches) == 1 and completed == ["interrupted"]
    [record] = _records(tmp_path / "records")
    assert record["status"] == "interrupted" and record["exception"]["type"] == "KeyboardInterrupt"
    assert record["transport"]["route"] == "text" and record["transport"]["argv"] == launcher.launches[0]["argv"]
    assert record["raw_stdout"].startswith('{"type": "system"')
    assert record["raw_stderr"] == "synthetic partial diagnostics"
    assert _scratch_is_clean(tmp_path) and not launcher.launches[0]["cwd"].exists()


def test_arguments_beyond_the_system_limit_stop_before_reservation(tmp_path, home, monkeypatch):
    monkeypatch.setattr(cli_transport, "ARGV_HEADROOM_BYTES", os.sysconf("SC_ARG_MAX"))
    transport, launcher, _ = _transport(tmp_path, home, [(claude_success(), "", 0)])
    context, reserved = _reserving_context(tmp_path)
    with pytest.raises(cli_transport.TransportStop, match="system limit"):
        _call(transport, tmp_path, engine="claude", context=context)
    assert reserved == [] and launcher.launches == []


def test_a_scoped_pdf_request_over_the_provider_byte_limit_fails_without_launch(tmp_path, home, monkeypatch):
    monkeypatch.setattr(cli_transport, "API_REQUEST_BYTES", 1_000)
    pdf = synthetic_pdf(tmp_path / "source.pdf", MIXED)
    transport, launcher, _ = _transport(tmp_path, home, [(claude_success(), "", 0)])
    context, reserved = _reserving_context(tmp_path, input_files=(pdf,), visual_pdf=VisualPdfRequest(pdf, (2,), True))
    with pytest.raises(cli_transport.CallRejected, match="provider request size"):
        _call(transport, tmp_path, engine="claude", context=context, inputs={"native_source_path": str(pdf)})
    assert reserved == [1] and launcher.launches == []
    assert _records(tmp_path / "records")[0]["status"] == "runner_error"
    assert _scratch_is_clean(tmp_path)
