"""Synthetic provider and filesystem checks; never starts a model process."""
from __future__ import annotations

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest

from marketsrecon import llm, recording


@pytest.fixture
def setup_call(tmp_path):
    prompt = tmp_path / "prompt.md"
    prompt.write_text("Read {{text}}.", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text("Synthetic document.", encoding="utf-8")
    context = recording.RecordingContext("fake-run", tmp_path / "records", "checker",
                                         "source-a", "char:0-20", ("candidate-a",), (source,))
    return prompt, context


def invoke(setup_call, responses, **kwargs):
    prompt, context = setup_call
    values = iter(responses)

    def runner(command, text):
        value = next(values)
        if isinstance(value, Exception):
            raise value
        if isinstance(value, subprocess.CompletedProcess):
            return value
        return subprocess.CompletedProcess(command, 0, stdout=value, stderr="diagnostic")

    return llm.call_parsed(prompt, {"source_id": "source-a"}, engine="claude", model="test-model",
                           effort="low", context=context, parser=json.loads, runner=runner,
                           template_vars={"text": "synthetic"}, **kwargs)


def records(context):
    index = json.loads((context.record_dir / "index.json").read_text())
    return index, [json.loads((context.record_dir / entry["file"]).read_text()) for entry in index["attempts"]]


def test_complete_record_and_exact_parser_replay(setup_call):
    result = invoke(setup_call, ['{"verdicts": [{"index": 0}], "extra": "as returned"}'])
    prompt, context = setup_call
    index, saved = records(context)
    assert index["record_count"] == 1
    assert result.record_paths == (context.record_dir / index["attempts"][0]["file"],)
    record = saved[0]
    assert record["parsed_payload"] == json.loads(record["response_text"]) == result.payload
    assert record["raw_response_json"] == result.payload
    assert record["run_id"] == "fake-run"
    assert record["invocation_id"] == index["attempts"][0]["invocation_id"] == context.invocation_id
    assert record["source_id"] == "source-a"
    assert record["chunk_id"] == "char:0-20"
    assert record["upstream_lineage"] == ["candidate-a"]
    assert record["full_prompt"].startswith("Read synthetic.")
    assert record["prompt_template"] == prompt.read_text()
    assert record["inputs"] == {"source_id": "source-a"}
    assert record["engine"] == "claude"
    assert record["model"] == "test-model"
    assert record["effort"] == "low"
    assert record["attempt"] == 1
    assert record["raw_stderr"] == "diagnostic"
    assert record["exit_code"] == 0
    assert record["status"] == "success"
    assert record["usage"] is None
    assert record["usage_reason"]
    assert record["provider_reported_cost_usd"] is None
    assert record["estimated_api_equivalent_cost"] is None
    assert record["actual_expenditure"] is None
    assert record["duration_seconds"] >= 0
    assert record["ended_at"] >= record["started_at"]
    for field in ("prompt_file_hash", "inputs_hash", "template_variables_hash", "implementation_hash", "configuration_hash"):
        assert len(record[field]) == 64
    assert len(record["input_file_hashes"]) == 1


def test_repairs_are_individual_attempts_with_shared_call_id(setup_call):
    result = invoke(setup_call, ["invalid", '{"fixed": true}'])
    index, saved = records(setup_call[1])
    assert index["record_count"] == 2
    assert len(result.record_paths) == result.attempts == 2
    assert [record["attempt"] for record in saved] == [1, 2]
    assert len({record["call_id"] for record in saved}) == 1
    assert saved[0]["status"] == "parse_error"
    assert saved[0]["parse_error"]["type"] == "JSONDecodeError"
    assert saved[1]["status"] == "success"
    assert "previous_response" in saved[1]["full_prompt"]
    assert saved[0]["full_prompt"] != saved[1]["full_prompt"]


def test_exhausted_repairs_are_all_recorded(setup_call):
    with pytest.raises(llm.LLMParseError, match="invalid LLM JSON after repair attempts: Expecting value"):
        invoke(setup_call, ["bad", "still bad"], max_repair_attempts=1)
    index, saved = records(setup_call[1])
    assert index["record_count"] == 2
    assert all(record["status"] == "parse_error" for record in saved)


@pytest.mark.parametrize("failure, status, stdout, stderr, exit_code", [
    (OSError("not installed"), "runner_error", "", "", None),
    (RuntimeError("runner failed"), "runner_error", "", "", None),
    (subprocess.TimeoutExpired(["fake"], 1, output=b"partial", stderr=b"late"), "timeout", "partial", "late", None),
    (subprocess.CalledProcessError(4, ["fake"], output="partial", stderr="failed"), "runner_error", "partial", "failed", 4),
])
def test_runner_exceptions_leave_records(setup_call, failure, status, stdout, stderr, exit_code):
    with pytest.raises(type(failure)):
        invoke(setup_call, [failure])
    index, saved = records(setup_call[1])
    assert index["record_count"] == 1
    assert saved[0]["status"] == status
    assert saved[0]["raw_stdout"] == stdout
    assert saved[0]["raw_stderr"] == stderr
    assert saved[0]["exit_code"] == exit_code
    assert saved[0]["exception"]["message"]


def test_nonzero_exit_records_usage_and_streams(setup_call):
    stdout = json.dumps({"type": "result", "result": "failed", "usage": {"input_tokens": 9}})
    with pytest.raises(RuntimeError, match="stderr explanation"):
        invoke(setup_call, [subprocess.CompletedProcess(["fake"], 2, stdout, "stderr explanation")])
    _, saved = records(setup_call[1])
    assert saved[0]["status"] == "engine_error"
    assert saved[0]["usage"]["input_tokens"] == 9
    assert saved[0]["raw_stdout"] == stdout


@pytest.mark.parametrize("cost", [0, 0.012])
def test_claude_usage_and_reported_cost_are_separate(setup_call, cost):
    raw = json.dumps({"type": "result", "result": '{"ok": true}', "is_error": False,
                      "usage": {"input_tokens": 20, "output_tokens": 0, "cache_read_input_tokens": 2,
                                "server_tool_use": {"web_search_requests": 1}}, "total_cost_usd": cost})
    result = invoke(setup_call, [raw])
    _, saved = records(setup_call[1])
    record = saved[0]
    assert result.payload == {"ok": True}
    assert record["raw_stdout"] == raw
    assert record["raw_provider_usage"]["server_tool_use"] == {"web_search_requests": 1}
    assert record["usage"]["source"] == "provider_reported"
    assert record["usage"]["output_tokens"] == 0
    assert record["provider_reported_cost_usd"] == cost
    assert record["estimated_api_equivalent_cost"] is None
    assert record["actual_expenditure"] is None


def test_codex_jsonl_uses_final_message_and_turn_usage(setup_call):
    prompt, context = setup_call
    events = [{"type": "thread.started", "thread_id": "fake-thread"},
              {"type": "item.completed", "item": {"type": "agent_message", "text": "intermediate"}},
              {"type": "item.completed", "item": {"type": "agent_message", "text": '{"final": true}'}},
              {"type": "turn.completed", "usage": {"input_tokens": 11, "cached_input_tokens": 3, "output_tokens": 5}}]
    raw = "\n".join(json.dumps(event) for event in events)
    result = llm.call_parsed(prompt, {}, engine="codex", context=context, parser=json.loads,
                             runner=lambda command, text: subprocess.CompletedProcess(command, 0, raw, ""))
    assert result.payload == {"final": True}
    _, saved = records(context)
    assert saved[0]["raw_stdout"] == raw
    assert saved[0]["usage"]["cached_input_tokens"] == 3
    assert saved[0]["provider_reported_cost_usd"] is None


@pytest.mark.parametrize("nonfinite", [float("nan"), float("inf"), float("-inf")])
@pytest.mark.parametrize("engine", ["claude", "codex"])
@pytest.mark.parametrize("outcome", ["success", "engine_error", "timeout"])
def test_nonfinite_provider_usage_is_safely_recorded(setup_call, nonfinite, engine, outcome):
    prompt, context = setup_call
    usage = {"input_tokens": nonfinite, "output_tokens": 7,
             "nested": {"values": [nonfinite, {"bad": nonfinite, "good": 3}]}}
    if engine == "claude":
        raw = json.dumps({"type": "result", "result": '{"ok": true}',
                          "usage": usage, "total_cost_usd": nonfinite})
    else:
        raw = "\n".join(json.dumps(event) for event in [
            {"type": "item.completed", "item": {"type": "agent_message", "text": '{"ok": true}'}},
            {"type": "turn.completed", "usage": usage},
        ])
    calls = []

    def runner(command, text):
        calls.append(text)
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(command, 1, output=raw)
        return subprocess.CompletedProcess(command, 1 if outcome == "engine_error" else 0, raw, "failed")

    if outcome == "success":
        result = llm.call_parsed(prompt, {}, engine=engine, context=context, parser=json.loads, runner=runner)
        assert result.payload == {"ok": True}
    else:
        exception = subprocess.TimeoutExpired if outcome == "timeout" else RuntimeError
        with pytest.raises(exception):
            llm.call_parsed(prompt, {}, engine=engine, context=context, parser=json.loads, runner=runner)

    index, saved = records(context)
    assert index["record_count"] == len(calls) == len(saved) == 1
    record = saved[0]
    assert index["attempts"][0]["status"] == record["status"] == outcome
    assert record["raw_stdout"] == raw
    assert record["raw_provider_usage"] == {"input_tokens": None, "output_tokens": 7,
                                             "nested": {"values": [None, {"bad": None, "good": 3}]}}
    assert record["usage"] == {"source": "provider_reported", "output_tokens": 7}
    assert record["provider_reported_cost_usd"] is None


@pytest.mark.parametrize("nonfinite", [float("nan"), float("inf"), float("-inf")])
def test_only_nonfinite_tokens_are_unknown(setup_call, nonfinite):
    raw = json.dumps({"type": "result", "result": "{}", "usage": {"input_tokens": nonfinite},
                      "total_cost_usd": nonfinite})
    invoke(setup_call, [raw])
    index, saved = records(setup_call[1])
    assert index["record_count"] == len(saved) == 1
    assert saved[0]["usage"] is None
    assert saved[0]["usage_reason"]
    assert saved[0]["raw_provider_usage"] == {"input_tokens": None}
    assert saved[0]["provider_reported_cost_usd"] is None


@pytest.mark.parametrize("raw", [
    '{"type":"result","is_error":true,"result":"provider unavailable"}',
])
def test_provider_error_is_recorded_and_not_repaired(setup_call, raw):
    with pytest.raises(RuntimeError, match="provider unavailable"):
        invoke(setup_call, [raw])
    index, saved = records(setup_call[1])
    assert index["record_count"] == 1
    assert saved[0]["status"] == "engine_error"


def test_missing_context_never_invokes_runner(tmp_path):
    seen = []
    prompt = tmp_path / "prompt.md"
    prompt.write_text("synthetic")
    with pytest.raises(ValueError, match="RecordingContext"):
        llm.call_parsed(prompt, {}, engine="claude", parser=json.loads,
                        runner=lambda *args: seen.append(args))
    assert seen == []


def test_missing_input_file_is_visible_before_runner(setup_call):
    prompt, context = setup_call
    context.input_files[0].unlink()
    seen = []
    with pytest.raises(recording.RecordingError, match="inputs"):
        llm.call_parsed(prompt, {}, engine="claude", parser=json.loads, context=context,
                        runner=lambda *args: seen.append(args))
    assert seen == []


def test_atomic_failure_preserves_previous_file_and_cleans_temp(tmp_path):
    target = tmp_path / "record.json"
    recording.atomic_json(target, {"old": True})
    with patch.object(recording.os, "replace", side_effect=OSError("disk failure")):
        with pytest.raises(recording.RecordingError, match="disk failure"):
            recording.atomic_json(target, {"new": True})
    assert json.loads(target.read_text()) == {"old": True}
    assert list(tmp_path.glob("*.tmp")) == []


def test_record_index_is_atomic_and_recovers_interrupted_index_update(setup_call):
    real_atomic = recording.atomic_json
    context = setup_call[1]

    def fail_index(path, value):
        if path.name == "index.json":
            raise OSError("index unavailable")
        return real_atomic(path, value)

    with patch.object(recording, "atomic_json", side_effect=fail_index):
        with pytest.raises(recording.RecordingError, match="index unavailable"):
            invoke(setup_call, ['{"ok": true}'])
    assert len(list(context.record_dir.glob("attempt-*.json"))) == 1
    assert not (context.record_dir / "index.json").exists()
    lines = recording.manifest_lines(context)
    index, saved = records(context)
    assert index["record_count"] == 1
    assert "- record count: 1" in lines
    assert saved[0]["status"] == "success"


def test_concurrent_calls_have_complete_index(setup_call):
    # Multiple subprocess callers may complete simultaneously within one run.
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda n: invoke(setup_call, [json.dumps({"n": n})]), range(12)))
    index, saved = records(setup_call[1])
    assert index["record_count"] == len(results) == 12
    assert len({record["call_id"] for record in saved}) == 12
    assert {record["parsed_payload"]["n"] for record in saved} == set(range(12))


def test_context_cannot_mix_runs_in_same_directory(setup_call):
    invoke(setup_call, ['{"first": true}'])
    prompt, context = setup_call
    other = recording.RecordingContext("different", context.record_dir, "checker")
    with pytest.raises(recording.RecordingError, match="different run"):
        invoke((prompt, other), ['{"second": true}'])
    assert records(context)[0]["record_count"] == 1


def test_typed_extraction_payload_replays_exactly_and_retains_unknown_json_fields(setup_call):
    prompt, context = setup_call
    raw = '{"candidates": [], "summary": "synthetic", "future_extra": {"x": 1}}'
    result = llm.call(prompt, {}, engine="claude", context=context,
                      runner=lambda command, text: subprocess.CompletedProcess(command, 0, raw, ""))
    _, saved = records(context)
    record = saved[0]
    assert recording.jsonable(llm.parse_response(record["response_text"])) == record["parsed_payload"]
    assert record["raw_response_json"]["future_extra"] == {"x": 1}
    assert result.candidates == []


def test_unexpected_parser_exception_is_recorded(setup_call):
    prompt, context = setup_call

    def parser(raw):
        raise LookupError("parser bug")

    with pytest.raises(LookupError, match="parser bug"):
        llm.call_parsed(prompt, {}, engine="claude", context=context, parser=parser,
                        runner=lambda command, text: subprocess.CompletedProcess(command, 0, "{}", ""))
    assert records(context)[1][0]["status"] == "parser_error"


def test_manifest_index_failure_is_a_recording_error(setup_call):
    with patch.object(recording.fcntl, "flock", side_effect=OSError("lock unavailable")):
        with pytest.raises(recording.RecordingError, match="lock unavailable"):
            recording.manifest_lines(setup_call[1])


def test_timeout_partial_usage_is_preserved(setup_call):
    raw = json.dumps({"type": "result", "result": "partial", "usage": {"input_tokens": 3}})
    with pytest.raises(subprocess.TimeoutExpired):
        invoke(setup_call, [subprocess.TimeoutExpired(["fake"], 1, output=raw)])
    record = records(setup_call[1])[1][0]
    assert record["status"] == "timeout"
    assert record["usage"]["input_tokens"] == 3


def test_empty_manifest_cannot_be_reassigned_to_another_run(setup_call):
    context = setup_call[1]
    recording.manifest_lines(context)
    with pytest.raises(recording.RecordingError, match="different run"):
        recording.manifest_lines(recording.RecordingContext("other", context.record_dir, "checker"))


def test_malformed_transport_is_recorded_and_repaired(setup_call):
    prompt, context = setup_call
    responses = iter(['{"type":"item.completed","item":"invalid"}', '{"candidates":[],"summary":"ok"}'])
    result = llm.call_parsed(prompt, {}, engine="codex", context=context, parser=llm.parse_response,
                             runner=lambda command, text: subprocess.CompletedProcess(command, 0, next(responses), ""))
    assert result.payload == ([], "ok")
    assert [record["status"] for record in records(context)[1]] == ["parse_error", "success"]


@pytest.mark.parametrize("payload", [{1, 2}, float("nan")])
def test_unrecordable_payload_does_not_trigger_repair(setup_call, payload):
    prompt, context = setup_call
    calls = []
    def runner(command, text):
        calls.append(text)
        return subprocess.CompletedProcess(command, 0, "{}", "")
    with pytest.raises(recording.RecordingError, match="parser payload"):
        llm.call_parsed(prompt, {}, engine="claude", context=context, parser=lambda _: payload, runner=runner)
    saved = records(context)[1]
    assert len(calls) == len(saved) == 1
    assert saved[0]["status"] == "recording_error"
    assert saved[0]["parsed_payload"] is None
    assert saved[0]["recording_error"]["type"] in {"TypeError", "ValueError"}


def test_nonfinite_raw_json_does_not_prevent_recording(setup_call):
    prompt, context = setup_call
    with pytest.raises(recording.RecordingError):
        llm.call_parsed(prompt, {}, engine="claude", context=context, parser=json.loads,
                        runner=lambda command, text: subprocess.CompletedProcess(command, 0, '{"x": NaN}', ""))
    saved = records(context)[1][0]
    assert saved["status"] == "recording_error"
    assert saved["raw_response_json"] is None


def test_index_recovers_unindexed_file_without_reopening_indexed_attempts(setup_call):
    invoke(setup_call, ['{"first": true}'])
    context = setup_call[1]
    index, saved = records(context)
    orphan = dict(saved[0], call_id="orphan", started_at="9999")
    recording.atomic_json(context.record_dir / "attempt-orphan-1.json", orphan)
    original = Path.read_text
    reads = []
    def tracked(path, *args, **kwargs):
        reads.append(path.name)
        return original(path, *args, **kwargs)
    with patch.object(Path, "read_text", tracked):
        recording.manifest_lines(context)
    assert index["attempts"][0]["file"] not in reads
    assert "attempt-orphan-1.json" in reads
    assert records(context)[0]["record_count"] == 2
