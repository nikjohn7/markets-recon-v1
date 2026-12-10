"""Exercise the CLI watchdog with synthetic streams and local non-model processes."""

import hashlib
import json
import os
import select
import subprocess
import sys

import pytest

from marketsrecon import llm, llm_watchdog as watchdog, run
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


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_default_transport_delivers_large_prompt_and_keeps_replay_argv(engine, monkeypatch, tmp_path):
    model = "claude-opus-5-5" if engine == "claude" else "gpt-6.2-sol"
    prompt_path = tmp_path / "prompt.md"
    prompt_path.write_text("évidence\n" * 20_000, encoding="utf-8")
    captured = []
    clip = "{\"text\":\"with a Unicode separator inside\"}"
    usage = {"input_tokens": 45, "output_tokens": 77}
    terminal = {"type": "result", "result": clip, "is_error": False,
                "usage": usage, "total_cost_usd": 0.01, "modelUsage": {model: {}}}
    events = ([{"type": "system", "subtype": "init"}, terminal] if engine == "claude" else
              [{"type": "item.completed", "item": {"id": "item_1", "type": "agent_message", "text": clip}},
               {"type": "turn.completed", "usage": usage}])
    expected_stdout = "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events)

    def start(argv, *, engine, stdin_prompt):
        captured.append((argv, stdin_prompt))
        assert len(stdin_prompt.encode("utf-8")) > 200_000
        script = (
            "import hashlib, sys; data = sys.stdin.buffer.read(); "
            "assert hashlib.sha256(data).hexdigest() == sys.argv[1]; "
            "sys.stdout.buffer.write(bytes.fromhex(sys.argv[2])); sys.stderr.write('diagnostics')"
        )
        completed = watchdog.run_cli([sys.executable, "-c", script, hashlib.sha256(stdin_prompt.encode()).hexdigest(),
                                      expected_stdout.encode().hex()], engine=engine, stdin_prompt=stdin_prompt)
        return subprocess.CompletedProcess(argv, completed.returncode, completed.stdout, completed.stderr)

    monkeypatch.setattr(llm, "run_cli", start)
    context = RecordingContext("synthetic", tmp_path / "records", "test")
    result = llm.call_parsed(prompt_path, {}, engine=engine, model=model, effort="high",
                             context=context, parser=json.loads)
    record = json.loads(result.record_paths[0].read_bytes())
    assert result.payload == json.loads(clip)
    assert record["response_text"] == clip
    assert record["raw_stdout"] == expected_stdout
    assert record["raw_stderr"] == "diagnostics"
    assert record["usage"] == {"source": "provider_reported", **usage}
    command, stdin_prompt = captured[0]
    canonical = llm.ENGINE_CONFIGS[engine].command(stdin_prompt, model=model, effort="high")
    assert record["command"] == canonical
    assert record["full_prompt"] == stdin_prompt
    assert record["transport_command"] == command
    assert record["prompt_transport"] == "stdin"
    if engine == "claude":
        assert command == ["claude", "-p", "--output-format", "stream-json", "--verbose",
                           "--include-partial-messages", "--model", model, "--effort", "high"]
        assert llm.claude_result(expected_stdout) == terminal
        assert record["provider_reported_cost_usd"] == 0.01
    else:
        assert command == [*canonical[:-1], "-"]
        assert record["provider_reported_cost_usd"] is None


@pytest.mark.parametrize("with_result", [False, True])
def test_claude_missing_or_error_result_is_an_engine_error_without_repair(with_result, monkeypatch, tmp_path):
    events = [{"type": "assistant", "message": {"content": [{"type": "text", "text": "{\"valid\": true}"}]}}]
    if with_result:
        events.append({"type": "result", "is_error": True, "errors": ["provider stopped"],
                       "usage": {"input_tokens": 33}, "total_cost_usd": 0.03})
    stdout = "".join(json.dumps(event) + "\n" for event in events)
    calls = []

    def fake(command, **options):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout, "")

    monkeypatch.setattr(llm, "run_cli", fake)
    context = RecordingContext("synthetic", tmp_path / "records", "test")
    prompt = tmp_path / "prompt.md"
    prompt.write_text("Synthetic request")
    message = "provider stopped" if with_result else "without a valid terminal result"
    with pytest.raises(RuntimeError, match=message) as error:
        llm.call_parsed(prompt, {}, engine="claude", parser=json.loads, context=context)
    assert len(calls) == 1
    record = json.loads(error.value.record_paths[0].read_bytes())
    assert record["status"] == "engine_error"
    assert record["raw_stdout"] == stdout
    assert record["usage"] == ({"source": "provider_reported", "input_tokens": 33} if with_result else None)
    assert record["provider_reported_cost_usd"] == (0.03 if with_result else None)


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

    def start(argv, **options):
        def launch(command, **settings):
            process = subprocess.Popen(command, pass_fds=(writer,), **settings)
            launches.append(process)
            return process

        return watchdog.run_cli([sys.executable, "-c", script, str(writer), inherited_child],
                                launch=launch, on_start=acknowledged_pids.append, **options)

    monkeypatch.setattr(llm, "run_cli", start)
    context = RecordingContext("synthetic", tmp_path / "records", "run")
    source = _md_source("s1", "Synthetic", "Synthetic outlook")
    work = tmp_path / "work"
    ingested = _ingested_md(source, work, "private synthetic prompt example")
    try:
        try:
            candidates, failures = run.analyze_source(ingested, work, taxonomy_block="", brain_text="",
                                                      engine="claude", context=context)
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
