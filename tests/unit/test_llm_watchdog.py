"""Exercise the CLI watchdog with synthetic streams and local non-model processes."""

import hashlib
import json
import os
import select
import signal
import subprocess
import sys

import pytest

from marketsrecon import llm, llm_watchdog as watchdog, run
from marketsrecon.cli_transport import CliTransport
from marketsrecon.recording import RecordingContext
from tests.unit.test_run import _ingested_md, _md_source


def _receive(stream, at, event):
    stream.receive((json.dumps(event) + "\n").encode(), at)


def test_claude_content_extends_deadline_past_initial_limit_until_it_stalls():
    stream = watchdog._ProgressWatchdog("claude", start=0)
    event = {"type": "stream_event", "uuid": "1", "event": {
        "type": "content_block_delta", "delta": {"type": "text_delta", "text": "some output"},
    }}
    assert stream.deadline == 780
    _receive(stream, 620, event)
    assert stream.deadline == 800
    second = {**event, "uuid": "2"}
    encoded = (json.dumps(second) + "\n").encode()
    stream.receive(encoded[:11], 789)
    assert stream.deadline == 800
    stream.receive(encoded[11:], 790)
    assert stream.deadline == 970
    _receive(stream, 890, {**event, "uuid": "3"})
    assert stream.deadline == 1_070
    for noise in (
        second, {"type": "stream_event", "event": {"type": "ping"}},
        {"type": "tool_progress", "elapsed_time_seconds": 100},
        {"type": "system", "subtype": "init"},
        {**event, "uuid": "4", "event": {"type": "content_block_delta", "delta": {
            "type": "thinking_delta", "thinking": "",
        }}},
    ):
        _receive(stream, 1_069, noise)
    assert stream.deadline == 890 + stream.grace


def test_codex_counts_item_milestones_and_strictly_advancing_plans():
    stream = watchdog._ProgressWatchdog("codex", start=0)
    reasoning = {"type": "item.completed", "item": {"id": "item_1", "type": "reasoning", "text": "summary"}}
    plan = {"type": "item.updated", "item": {"id": "item_2", "type": "todo_list",
                "items": [{"text": "Read source", "completed": True}, {"text": "Reply", "completed": False}]}}
    assert stream.deadline == 1_500
    _receive(stream, 1_300, reasoning)
    assert stream.deadline == 1_600
    _receive(stream, 1_570, plan)
    assert stream.deadline == 1_870
    _receive(stream, 1_750, {"type": "turn.started"})
    _receive(stream, 1_800, {"type": "item.completed", "item": {"id": "warning", "type": "error", "message": "retry"}})
    _receive(stream, 1_850, reasoning)
    _receive(stream, 1_860, plan)
    assert stream.deadline == 1_870


_ECHO = (
    "import hashlib, sys; data = sys.stdin.buffer.read(); "
    "sys.stdout.buffer.write(bytes.fromhex(sys.argv[1])); "
    "sys.stderr.write(hashlib.sha256(data).hexdigest())"
)


def _transport(tmp_path, stdout, captured):
    """A real local process stands in for the model CLI and echoes canned output."""
    def launch(argv, **settings):
        captured.append((argv, settings))
        return subprocess.Popen([sys.executable, "-c", _ECHO, stdout.encode().hex()], **settings)

    environ = {"HOME": str(tmp_path / "home"), "PATH": os.environ.get("PATH", ""), "UNRELATED_SECRET": "x"}
    return CliTransport(launch=launch, environ=environ, scratch_root=tmp_path)


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_default_transport_delivers_large_prompt_and_keeps_replay_argv(engine, monkeypatch, tmp_path):
    model = "claude-opus-5-5" if engine == "claude" else "gpt-6.2-sol"
    prompt_path = tmp_path / "prompt.md"
    prompt_path.write_text("évidence\n" * 20_000, encoding="utf-8")
    captured = []
    clip = "{\"text\":\"with a Unicode separator\u2028inside\"}"
    usage = {"input_tokens": 45, "output_tokens": 77}
    terminal = {"type": "result", "result": clip, "is_error": False, "num_turns": 1,
                "usage": usage, "total_cost_usd": 0.01, "modelUsage": {model: {}}}
    events = ([{"type": "system", "subtype": "init"},
               {"type": "assistant", "message": {"content": [{"type": "text", "text": clip}],
                                                 "stop_reason": "end_turn"}}, terminal]
              if engine == "claude" else
              [{"type": "thread.started"}, {"type": "turn.started"},
               {"type": "item.completed", "item": {"id": "item_1", "type": "agent_message", "text": clip}},
               {"type": "turn.completed", "usage": usage}])
    expected_stdout = "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events)
    monkeypatch.setattr(llm, "_default_runner", _transport(tmp_path, expected_stdout, captured))
    context = RecordingContext("synthetic", tmp_path / "records", "test")
    result = llm.call_parsed(prompt_path, {}, engine=engine, model=model, effort="high",
                             context=context, parser=json.loads)
    record = json.loads(result.record_paths[0].read_bytes())
    assert result.payload == json.loads(clip)
    assert record["response_text"] == clip
    assert record["raw_stdout"] == expected_stdout
    assert len(record["full_prompt"].encode("utf-8")) > 200_000
    assert record["raw_stderr"] == hashlib.sha256(record["full_prompt"].encode("utf-8")).hexdigest()
    assert record["usage"] == {"source": "provider_reported", **usage}
    [(command, settings)] = captured
    canonical = llm.ENGINE_CONFIGS[engine].command(record["full_prompt"], model=model, effort="high")
    assert record["command"] == canonical
    transport = record["transport"]
    assert transport["argv"] == command
    assert transport["prompt_transport"] == "stdin"
    assert transport["route"] == "text"
    assert "UNRELATED_SECRET" not in settings["env"]
    assert not list(tmp_path.glob("marketsrecon-call-*"))
    if engine == "claude":
        assert command[:10] == ["claude", "-p", "--output-format", "stream-json", "--verbose",
                                "--include-partial-messages", "--model", model, "--effort", "high"]
        assert command[command.index("--max-turns") + 1] == "1"
        assert transport["output_token_limit"] == 128_000
        assert llm.claude_result(expected_stdout) == terminal
        assert record["provider_reported_cost_usd"] == 0.01
    else:
        assert command[:3] == ["codex", "-a", "never"] and command[-2:] == ["--", "-"]
        assert transport["output_token_limit"] is None
        assert record["provider_reported_cost_usd"] is None


@pytest.mark.parametrize("with_result", [False, True])
def test_claude_missing_or_error_result_is_an_engine_error_without_repair(with_result, monkeypatch, tmp_path):
    events = [{"type": "assistant", "message": {"content": [{"type": "text", "text": "{\"valid\": true}"}]}}]
    if with_result:
        events.append({"type": "result", "is_error": True, "errors": ["provider stopped"],
                       "usage": {"input_tokens": 33}, "total_cost_usd": 0.03})
    stdout = "".join(json.dumps(event) + "\n" for event in events)
    calls = []
    monkeypatch.setattr(llm, "_default_runner", _transport(tmp_path, stdout, calls))
    context = RecordingContext("synthetic", tmp_path / "records", "test")
    prompt = tmp_path / "prompt.md"
    prompt.write_text("Synthetic request")
    message = "provider stopped" if with_result else "without a valid terminal result"
    with pytest.raises(RuntimeError, match=message) as error:
        llm.call_parsed(prompt, {}, engine="claude", model="claude-opus-5-5", parser=json.loads, context=context)
    assert len(calls) == 1
    record = json.loads(error.value.record_paths[0].read_bytes())
    assert record["status"] == "engine_error"
    assert record["raw_stdout"] == stdout
    assert record["usage"] == ({"source": "provider_reported", "input_tokens": 33} if with_result else None)
    assert record["provider_reported_cost_usd"] == (0.03 if with_result else None)


@pytest.mark.parametrize("failure", ["interrupt", "observer"])
def test_launch_failure_stops_and_reaps_the_cli_before_removing_its_group(monkeypatch, failure):
    launches = []
    reports = []
    starts = []

    def launch(command, **settings):
        process = subprocess.Popen(command, **settings)
        launches.append(process)
        if failure == "interrupt":
            # A worker receives SIGINT after the child exists but before registration.
            signal.raise_signal(signal.SIGINT)
        return process

    def observe(pid, running):
        reports.append((pid, running, launches[0].returncode))
        if running and failure == "observer":
            raise RuntimeError("registration failed")

    monkeypatch.setattr(watchdog, "_group_observer", observe)
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        with pytest.raises(KeyboardInterrupt if failure == "interrupt" else RuntimeError):
            watchdog.run_cli([sys.executable, "-c", "import time; time.sleep(15)"], engine="codex",
                             launch=launch, on_start=starts.append, stdin_prompt="synthetic")
        assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
        [process] = launches
        assert process.returncode is not None
        assert reports == [(process.pid, True, None), (process.pid, False, process.returncode)]
        assert starts == []
        assert all(pipe.closed for pipe in (process.stdin, process.stdout, process.stderr))
    finally:
        signal.signal(signal.SIGINT, previous)
        for process in launches:
            if process.poll() is None:
                process.kill()
                process.wait()


def test_cli_inherits_an_unblocked_interrupt():
    script = "import signal; print(signal.SIGINT in signal.pthread_sigmask(signal.SIG_BLOCK, []))"
    result = watchdog.run_cli([sys.executable, "-c", script], engine="codex")
    assert result.stdout.strip() == "False"


def test_failed_local_stop_leaves_group_for_coordinator(monkeypatch):
    reports = []
    launches = []

    def fail_stop(process):
        launches.append(process)
        raise OSError("synthetic stop failure")

    def interrupt(pid):
        raise KeyboardInterrupt

    monkeypatch.setattr(watchdog, "_group_observer", lambda pid, running: reports.append((pid, running)))
    monkeypatch.setattr(watchdog, "_stop_process", fail_stop)
    try:
        with pytest.raises(KeyboardInterrupt):
            watchdog.run_cli([sys.executable, "-c", "import time; time.sleep(15)"], engine="codex",
                             on_start=interrupt)
        [process] = launches
        assert reports == [(process.pid, True)]
    finally:
        for process in launches:
            process.kill()
            process.wait()


def test_cli_makes_progress_then_stalls_is_recorded_and_stops_its_process_group(monkeypatch, tmp_path):
    monkeypatch.setitem(watchdog.WATCHDOG_LIMITS, "claude", (0, 1))
    reader, writer = os.pipe()
    inherited_child = (
        "import os, signal, sys, time; signal.signal(signal.SIGINT, signal.SIG_IGN); "
        "os.write(int(sys.argv[1]), b'1'); time.sleep(60)"
    )
    script = "\n".join((
        "import json, os, subprocess, sys, time",
        "fd = int(sys.argv[1])",
        "sys.stdin.buffer.read()",
        "subprocess.Popen([sys.executable, '-c', sys.argv[2], sys.argv[1]], pass_fds=(fd,))",
        "os.close(fd)",
        "print('{\"type\":\"system\",\"subtype\":\"init\"}', flush=True)",
        "print('local diagnostic', file=sys.stderr, flush=True)",
        "for index in range(5):",
        "    print(json.dumps({'type': 'stream_event', 'uuid': str(index), 'event': {",
        "        'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': f'progress-{index}'},",
        "    }}), flush=True)",
        "    time.sleep(0.3)",
        "while True:",
        "    print('{\"type\":\"stream_event\",\"event\":{\"type\":\"ping\"}}', flush=True)",
        "    time.sleep(0.05)",
    ))
    launches = []
    acknowledged_pids = []

    def launch(command, **settings):
        process = subprocess.Popen([sys.executable, "-c", script, str(writer), inherited_child],
                                   pass_fds=(writer,), **settings)
        launches.append(process)
        return process

    environ = {"HOME": str(tmp_path / "home"), "PATH": os.environ.get("PATH", "")}
    monkeypatch.setattr(llm, "_default_runner", CliTransport(
        launch=launch, environ=environ, scratch_root=tmp_path, on_start=acknowledged_pids.append))
    context = RecordingContext("synthetic", tmp_path / "records", "run")
    source = _md_source("s1", "Synthetic", "Synthetic outlook")
    work = tmp_path / "work"
    ingested = _ingested_md(source, work, "private synthetic prompt example")
    try:
        try:
            candidates, failures = run.analyze_source(ingested, work, taxonomy_block="", brain_text="",
                                                      engine="claude", model="claude-opus-5-5", context=context)
        finally:
            os.close(writer)
        assert not candidates
        assert len(launches) == 1 and launches[0].returncode is not None
        assert acknowledged_pids == [launches[0].pid]
        assert select.select([reader], [], [], 2)[0] == [reader]
        assert os.read(reader, 1) == b"1"
        assert select.select([reader], [], [], 2)[0] == [reader]
        assert os.read(reader, 1) == b""  # The SIGINT-ignoring child no longer holds the pipe.
    finally:
        os.close(reader)
    assert len(failures) == 1
    assert failures[0].reason_code == "engine_error"
    assert "no observable progress" in failures[0].message
    assert "private synthetic prompt" not in failures[0].message
    index = json.loads((context.record_dir / "index.json").read_bytes())
    record = json.loads((context.record_dir / index["attempts"][0]["file"]).read_bytes())
    assert len(index["attempts"]) == 1
    assert record["status"] == "timeout"
    assert record["exception"]["type"] == "ModelCallTimeout"
    assert '"text": "progress-4"' in record["raw_stdout"]  # Emitted beyond the initial deadline.
    assert '"type":"ping"' in record["raw_stdout"]
    assert "local diagnostic" in record["raw_stderr"]
    assert record["usage"] is None


def test_codex_model_defaults_to_the_allowlist_default_on_the_transport(tmp_path):
    from marketsrecon.cli_transport import TransportResult

    seen = []

    class Runner:
        def check_request(self, request):
            seen.append(request.model)

        def run_request(self, request):
            completed = subprocess.CompletedProcess(request.command, 0, '{"ok": true}', "")
            return TransportResult(completed, {"route": "text"})

    prompt_path = tmp_path / "prompt.md"
    prompt_path.write_text("synthetic\n", encoding="utf-8")
    context = RecordingContext("synthetic", tmp_path / "records", "test")
    llm.call_parsed(prompt_path, {}, engine="codex", model=None, effort="high",
                    runner=Runner(), context=context, parser=lambda text: text)
    assert seen == [llm.DEFAULT_CODEX_MODEL]
