from __future__ import annotations

import subprocess
import tempfile
import unittest
import hashlib
from pathlib import Path

from marketsrecon.llm import (
    CODEX_MODELS,
    DEFAULT_CODEX_MODEL,
    ENGINE_CONFIGS,
    call,
    call_parsed,
    parse_arbitration,
    parse_groups,
    parse_response,
    parse_verdicts,
    resolve_codex_model,
)
from marketsrecon.schemas import SchemaError
from marketsrecon.recording import RecordingContext


class LLMTest(unittest.TestCase):
    def test_recording_aware_runner_receives_declared_hashes_on_each_attempt(self) -> None:
        seen = []
        class RecordingAwareRunner:
            def __call__(self, command, prompt):
                raise AssertionError("recording-aware dispatch was not used")

            def run_recorded(self, command, prompt, input_file_hashes):
                seen.append(dict(input_file_hashes))
                input_file_hashes.clear()  # cannot mutate the next attempt's metadata
                return subprocess.CompletedProcess(command, 0, "bad" if len(seen) == 1 else _valid_response(), "")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            prompt_path, source = root / "prompt.md", root / "source.md"
            prompt_path.write_text("Analyze.")
            source.write_text("synthetic input")
            call(prompt_path, {}, engine="claude", runner=RecordingAwareRunner(),
                 context=RecordingContext("test", root / "records", "test", input_files=(source,)))
            expected = {str(source.resolve()): hashlib.sha256(source.read_bytes()).hexdigest()}
        self.assertEqual([expected, expected], seen)

    def test_engines_are_configured_for_swapping(self) -> None:
        self.assertEqual(("claude", "-p"), ENGINE_CONFIGS["claude"].command_prefix)
        self.assertEqual(("codex", "exec"), ENGINE_CONFIGS["codex"].command_prefix)

    def test_claude_command_carries_model_and_effort(self) -> None:
        command = ENGINE_CONFIGS["claude"].command("go", model="fable", effort="high")
        self.assertEqual(["claude", "-p", "--output-format", "json", "--model", "fable", "--effort", "high", "go"], command)

    def test_codex_default_model_command_disables_interactive_hooks(self) -> None:
        # A Stop hook can replace valid extraction JSON with its own reply.
        command = ENGINE_CONFIGS["codex"].command("go", effort="high")
        self.assertEqual(
            ["codex", "exec", "--json", "-c", "features.hooks=false", "-m", "gpt-5.5", "-c", 'model_reasoning_effort="high"', "go"],
            command,
        )
        self.assertEqual("gpt-5.5", DEFAULT_CODEX_MODEL)

    def test_codex_command_carries_each_allowlisted_model(self) -> None:
        for model in CODEX_MODELS:
            command = ENGINE_CONFIGS["codex"].command("go", model=model, effort="high")
            self.assertEqual(
                ["codex", "exec", "--json", "-c", "features.hooks=false", "-m", model, "-c", 'model_reasoning_effort="high"', "go"],
                command,
            )

    def test_call_rejects_offlist_codex_model(self) -> None:
        with self.assertRaises(ValueError):
            call("unused.md", {}, engine="codex", model="o3", runner=lambda c, p: None)

    def test_retired_sol_model_is_not_selectable(self) -> None:
        self.assertNotIn("gpt-6.1-sol", CODEX_MODELS)
        self.assertIn("gpt-6.2-sol", CODEX_MODELS)
        with self.assertRaises(ValueError):
            call("unused.md", {}, engine="codex", model="gpt-6.1-sol", runner=lambda c, p: None)

    def test_call_accepts_allowlisted_codex_model(self) -> None:
        commands: list[list[str]] = []

        def runner(command: list[str], prompt: str) -> subprocess.CompletedProcess[str]:
            commands.append(command)
            return subprocess.CompletedProcess(command, 0, stdout=_valid_response(), stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            prompt_path = Path(temp_dir) / "prompt.md"
            prompt_path.write_text("Analyze.", encoding="utf-8")
            call(prompt_path, {"chunk_id": "p1-5"}, engine="codex", model="gpt-5.6-sol",
                 effort="high", runner=runner, context=RecordingContext("test", Path(temp_dir) / "records", "test"))

        self.assertIn("gpt-5.6-sol", commands[0])

    def test_minimal_effort_is_rejected_for_every_codex_model(self) -> None:
        # The codex floor is `low`; minimal is never accepted, not even on gpt-5.5.
        for model in (None, "gpt-5.5", "gpt-5.6-terra"):
            with self.assertRaises(ValueError):
                call("unused.md", {}, engine="codex", model=model, effort="minimal",
                     runner=lambda c, p: None)

    def test_resolve_codex_model_defaults_and_validates(self) -> None:
        self.assertEqual("gpt-5.5", resolve_codex_model(None))
        self.assertEqual("gpt-5.6-luna", resolve_codex_model("gpt-5.6-luna"))
        with self.assertRaises(ValueError):
            resolve_codex_model("gpt-9")

    def test_call_rejects_unknown_effort(self) -> None:
        with self.assertRaises(ValueError):
            call("unused.md", {}, engine="claude", effort="ultra", runner=lambda c, p: None)

    def test_parse_response_accepts_fenced_json(self) -> None:
        candidates, summary = parse_response(f"```json\n{_valid_response()}\n```")

        self.assertEqual("ok", summary)
        self.assertEqual("Emerging Markets Equities", candidates[0].sub_asset_class)

    def test_call_repairs_once_after_invalid_json(self) -> None:
        responses = iter(["not json", _valid_response()])
        commands: list[list[str]] = []

        def runner(command: list[str], prompt: str) -> subprocess.CompletedProcess[str]:
            commands.append(command)
            return subprocess.CompletedProcess(command, 0, stdout=next(responses), stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            prompt_path = Path(temp_dir) / "prompt.md"
            prompt_path.write_text("Analyze.", encoding="utf-8")
            result = call(prompt_path, {"chunk_id": "p1-5"}, engine="codex", runner=runner, context=RecordingContext("test", Path(temp_dir) / "records", "test"))

        self.assertEqual("codex", result.engine)
        self.assertEqual(2, result.attempts)
        self.assertEqual("codex", commands[0][0])
        self.assertEqual("exec", commands[0][1])


    def test_template_vars_fill_prompt_body_before_dispatch(self) -> None:
        seen: list[str] = []

        def runner(command: list[str], prompt: str) -> subprocess.CompletedProcess[str]:
            seen.append(prompt)
            return subprocess.CompletedProcess(command, 0, stdout=_valid_response(), stderr="")

        with tempfile.TemporaryDirectory() as temp_dir:
            prompt_path = Path(temp_dir) / "prompt.md"
            prompt_path.write_text("Taxonomy:\n{{taxonomy}}\nGo.", encoding="utf-8")
            call(
                prompt_path,
                {"chunk_id": "p1-5"},
                engine="claude",
                runner=runner, context=RecordingContext("test", Path(temp_dir) / "records", "test"),
                template_vars={"taxonomy": "- Global Equities"},
            )

        self.assertIn("- Global Equities", seen[0])
        self.assertNotIn("{{taxonomy}}", seen[0])


class StepParserTest(unittest.TestCase):
    def test_parse_verdicts_rejects_non_objects(self) -> None:
        with self.assertRaises(ValueError):
            parse_verdicts('{"verdicts": [null]}')

    def test_parse_verdicts_returns_typed_verdicts(self) -> None:
        raw = (
            '{"verdicts": [{"index": 1, "supports_view": "pass", '
            '"forward_looking": "unclear", "asset_match": "pass", '
            '"evidence_strength": "thin", "note": "thin stance"}]}'
        )

        verdicts = parse_verdicts(raw)

        self.assertEqual(1, verdicts[0].index)
        self.assertEqual("thin", verdicts[0].evidence_strength)
        self.assertFalse(verdicts[0].all_pass)
        self.assertEqual([], verdicts[0].failed_questions())

    def test_parse_verdicts_accepts_legacy_missing_evidence_strength(self) -> None:
        raw = (
            '{"verdicts": [{"index": 0, "supports_view": "pass", '
            '"forward_looking": "pass", "asset_match": "pass"}]}'
        )

        verdicts = parse_verdicts(raw)

        self.assertEqual("", verdicts[0].evidence_strength)

    def test_parse_verdicts_rejects_unknown_verdict_value(self) -> None:
        raw = (
            '{"verdicts": [{"index": 0, "supports_view": "maybe", '
            '"forward_looking": "pass", "asset_match": "pass"}]}'
        )

        with self.assertRaises(SchemaError):
            parse_verdicts(raw)

    def test_parse_verdicts_rejects_unknown_evidence_strength(self) -> None:
        raw = (
            '{"verdicts": [{"index": 0, "supports_view": "pass", '
            '"forward_looking": "pass", "asset_match": "pass", '
            '"evidence_strength": "strong"}]}'
        )

        with self.assertRaises(SchemaError):
            parse_verdicts(raw)

    def test_parse_arbitration_accepts_winner_and_null(self) -> None:
        self.assertEqual(
            (1, "published dial wins"),
            parse_arbitration('{"winning_index": 1, "reasoning": "published dial wins"}'),
        )
        self.assertEqual(
            (None, "two horizons"),
            parse_arbitration('{"winning_index": null, "reasoning": "two horizons"}'),
        )

    def test_parse_arbitration_requires_reasoning(self) -> None:
        with self.assertRaises(ValueError):
            parse_arbitration('{"winning_index": 0, "reasoning": ""}')

    def test_parse_groups_returns_groups_and_unmatched_notes(self) -> None:
        raw = (
            '{"groups": [{"source_ids": ["schroders-review", "schroders-outlook"], '
            '"note": "combine the Schroders pair"}], '
            '"unmatched_notes": ["also merge the Fidelity docs"]}'
        )

        groups, unmatched = parse_groups(raw)

        self.assertEqual(
            [(["schroders-review", "schroders-outlook"], "combine the Schroders pair")], groups
        )
        self.assertEqual(["also merge the Fidelity docs"], unmatched)

    def test_parse_groups_rejects_single_member_groups(self) -> None:
        with self.assertRaises(ValueError):
            parse_groups('{"groups": [{"source_ids": ["only-one"], "note": "n"}]}')

    def test_call_parsed_uses_supplied_parser_and_engine_settings(self) -> None:
        commands: list[list[str]] = []

        def runner(command: list[str], prompt: str) -> subprocess.CompletedProcess[str]:
            commands.append(command)
            return subprocess.CompletedProcess(
                command,
                0,
                stdout='{"winning_index": 0, "reasoning": "specific beats general"}',
                stderr="",
            )

        with tempfile.TemporaryDirectory() as temp_dir:
            prompt_path = Path(temp_dir) / "prompt.md"
            prompt_path.write_text("Arbitrate.", encoding="utf-8")
            result = call_parsed(
                prompt_path,
                {"sub_asset_class": "Cash"},
                engine="codex",
                effort="medium",
                runner=runner, context=RecordingContext("test", Path(temp_dir) / "records", "test"),
                parser=parse_arbitration,
            )

        self.assertEqual((0, "specific beats general"), result.payload)
        self.assertIn('model_reasoning_effort="medium"', commands[0])

    def test_interrupt_after_provider_returns_completes_the_reservation_once(self) -> None:
        reserved: list[dict] = []
        completed: list[tuple[Path, dict]] = []

        def reserve(context: RecordingContext, record: dict):
            reserved.append(dict(record))
            return lambda path, saved: completed.append((path, dict(saved)))

        def runner(command: list[str], prompt: str) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(command, 0, stdout="provider output", stderr="")

        def interrupted_parser(text: str):
            raise KeyboardInterrupt

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            prompt_path = root / "prompt.md"
            prompt_path.write_text("Arbitrate.", encoding="utf-8")
            context = RecordingContext("test", root / "records", "test", reserve_attempt=reserve)
            with self.assertRaises(KeyboardInterrupt):
                call_parsed(prompt_path, {}, engine="codex", runner=runner, context=context,
                            parser=interrupted_parser)
            saved = sorted((root / "records").glob("attempt-*.json"))
            self.assertEqual(1, len(saved))
            self.assertEqual(1, len(reserved))
            self.assertEqual(1, len(completed))
            path, record = completed[0]
            self.assertEqual(saved[0], path)
            self.assertEqual("interrupted", record["status"])
            self.assertEqual("provider output", record["raw_stdout"])
            self.assertEqual("KeyboardInterrupt", record["exception"]["type"])


def _valid_response() -> str:
    return """
{
  "summary": "ok",
  "candidates": [
    {
      "source_id": "source-1",
      "chunk_id": "p1-5",
      "sub_asset_raw": "EM equities",
      "sub_asset_class": "Emerging Markets Equities",
      "taxonomy_match": "semantic",
      "view": "O",
      "call_language": "implied",
      "evidence_kind": "prose",
      "evidence_quote": "EM equities are favored in the outlook.",
      "locator": "p.3",
      "reasoning": "The manager favors the asset class.",
      "conflict": false
    }
  ]
}
"""


if __name__ == "__main__":
    unittest.main()
