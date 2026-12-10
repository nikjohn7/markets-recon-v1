"""Regression net for the model matrix (revamp 2026-10-23; previous 2026-07-10).

Every LLM call site's no-flags default must resolve to exactly this matrix. This
is the single place a future revamp updates; if any tool's default drifts, the
matching assertion here fails. The matrix (see the build instructions / STATE.md):

    analyze              codex / gpt-6.2-sol  / high
    checker              claude / claude-opus-5-5  / high
    arbiter (conflict)   claude / claude-sonnet-5-5 / high
    grouper              codex / gpt-6-luna   / high
    quote visual verify  claude / claude-haiku-5-5 / high (also the qualifier page check)
    preflight            claude / claude-sonnet-5-5 / low
    reconcile scope gate claude / claude-opus-5-5   / medium
    summarize digest     claude / claude-sonnet-5-5 / medium (pinned id)
    summarize firmpages  claude / claude-sonnet-5-5 / high  (pinned id)
    shared-evidence gate codex / gpt-6.1-terra / high
    batch reconcile      codex / gpt-6.2-sol  / medium (frozen in batch plans; near-leaf step only)
"""

from __future__ import annotations

import unittest

from marketsrecon import preflight, reconcile, summarize
from marketsrecon.run import build_parser
from marketsrecon.engine_settings import resolve_engine_settings


class RunCliMatrixTest(unittest.TestCase):
    def test_bare_run_resolves_to_the_matrix(self) -> None:
        args = build_parser().parse_args(["--sources", "sources.csv", "--run-id", "x"])
        self.assertEqual(("codex", None, "high"), (args.engine, args.model, args.effort))
        self.assertEqual(
            ("claude", "claude-opus-5-5", "high"),
            (args.checker_engine, args.checker_model, args.checker_effort),
        )
        self.assertEqual(
            ("claude", "claude-sonnet-5-5", "high"),
            (args.arbiter_engine, args.arbiter_model, args.arbiter_effort),
        )
        self.assertEqual(
            ("codex", "gpt-6-luna", "high"),
            (args.grouper_engine, args.grouper_model, args.grouper_effort),
        )
        self.assertEqual(
            ("claude", "claude-haiku-5-5", "high"),
            (args.quote_visual_engine, args.quote_visual_model, args.quote_visual_effort),
        )
        self.assertEqual(
            ("codex", None, "high"),  # resolved per engine in main()
            (args.evidence_engine, args.evidence_model, args.evidence_effort),
        )
        self.assertFalse(args.checker_context)
        self.assertFalse(args.no_evidence_gate)  # the gate is on by default

    def test_bare_run_analyzes_with_the_current_sol_model(self) -> None:
        from unittest.mock import patch
        from marketsrecon import run

        seen = {}

        def capture(**kwargs):
            seen.update(kwargs)
            raise SystemExit(0)

        with patch.object(run, "run_pipeline", side_effect=capture), \
                patch.object(run, "load_sources", return_value=[]), \
                patch("sys.argv", ["run", "--sources", "sources.csv", "--run-id", "x"]):
            with self.assertRaises(SystemExit):
                run.main()
        self.assertEqual(("codex", "gpt-6.2-sol", "high"), (seen["engine"], seen["model"], seen["effort"]))
        self.assertEqual(
            ("codex", "gpt-6.1-terra", "high"),
            (seen["evidence_engine"], seen["evidence_model"], seen["evidence_effort"]),
        )

    def test_claude_evidence_engine_does_not_inherit_the_codex_model(self) -> None:
        from unittest.mock import patch
        from marketsrecon import run

        argv = ["run", "--sources", "sources.csv", "--run-id", "x", "--evidence-engine", "claude"]
        with patch.object(run, "run_pipeline") as pipeline, \
                patch.object(run, "load_sources", return_value=[]), patch("sys.argv", argv):
            with self.assertRaises(SystemExit):
                run.main()
        pipeline.assert_not_called()

    def test_pipeline_defaults_match_the_cli_matrix(self) -> None:
        from marketsrecon import run

        args = build_parser().parse_args(["--sources", "sources.csv", "--run-id", "x"])
        defaults = run.run_pipeline.__kwdefaults__
        for prefix in ("checker", "arbiter", "grouper", "quote_visual", "evidence"):
            for field in ("engine", "model", "effort"):
                value = getattr(args, f"{prefix}_{field}")
                if (prefix, field, value) == ("evidence", "model", None):
                    value = run.sharedevidence.DEFAULT_MODEL  # main() resolves the codex default
                self.assertEqual(value, defaults[f"{prefix}_{field}"])
        self.assertEqual(args.checker_context, defaults["checker_context"])
        self.assertEqual(not args.no_evidence_gate, defaults["evidence_gate"])

    def test_codex_allowlist_includes_the_evidence_gate_model(self) -> None:
        from marketsrecon import llm

        self.assertIn("gpt-6.1-terra", llm.CODEX_MODELS)
        self.assertEqual(("gpt-6.1-terra", "high"), resolve_engine_settings("codex", "gpt-6.1-terra", "high"))
        self.assertEqual("gpt-5.5", llm.DEFAULT_CODEX_MODEL)

    def test_claude_requires_explicit_model(self) -> None:
        args = build_parser().parse_args(["--sources", "sources.csv", "--run-id", "x", "--engine", "claude"])
        with self.assertRaisesRegex(ValueError, "model is required"):
            resolve_engine_settings(args.engine, args.model, args.effort)


class PreflightMatrixTest(unittest.TestCase):
    def test_defaults(self) -> None:
        self.assertEqual(
            ("claude", "claude-sonnet-5-5", "low"),
            (preflight.DEFAULT_ENGINE, preflight.DEFAULT_MODEL, preflight.DEFAULT_EFFORT),
        )


class ReconcileMatrixTest(unittest.TestCase):
    def test_bare_scope_gate_resolves_to_claude_opus_medium(self) -> None:
        args = reconcile.build_parser().parse_args(["--outputs", "a.csv", "--out-dir", "d"])
        model = reconcile._resolve_model(args.engine, args.model)
        self.assertEqual(("claude", "claude-opus-5-5", "medium"), (args.engine, model, args.effort))

    def test_run_reconcile_signature_defaults_match(self) -> None:
        kw = reconcile.run_reconcile.__kwdefaults__
        self.assertEqual("claude-opus-5-5", kw["model"])
        self.assertEqual("medium", kw["effort"])

    def test_near_leaf_flag_is_opt_in_and_inherits_the_scope_model(self) -> None:
        # The Phase 3 near-leaf pass adds no independent model default: it is off
        # by default and, when on, reuses run_reconcile's engine/model/effort.
        args = reconcile.build_parser().parse_args(["--outputs", "a.csv", "--out-dir", "d"])
        self.assertFalse(args.near_leaf)
        self.assertFalse(reconcile.run_reconcile.__kwdefaults__["near_leaf"])


class SummarizeMatrixTest(unittest.TestCase):
    def test_digest_and_firmpages_use_pinned_sonnet_defaults(self) -> None:
        self.assertEqual("claude-sonnet-5-5", summarize.PINNED_DIGEST_SONNET_ID)
        self.assertEqual("claude-sonnet-5-5", summarize.PINNED_FIRMPAGE_SONNET_ID)
        self.assertEqual(
            ("claude", "claude-sonnet-5-5", "medium"),
            (summarize.DIGEST_ENGINE, summarize.DIGEST_MODEL, summarize.DIGEST_EFFORT),
        )
        self.assertEqual(
            ("claude", "claude-sonnet-5-5", "high"),
            (summarize.FIRMPAGE_ENGINE, summarize.FIRMPAGE_MODEL, summarize.FIRMPAGE_EFFORT),
        )


if __name__ == "__main__":
    unittest.main()
