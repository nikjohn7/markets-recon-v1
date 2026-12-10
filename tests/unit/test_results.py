"""Authoritative results contract: synthetic data only. No model, network or private file."""
from __future__ import annotations

import ast
from dataclasses import fields, is_dataclass, replace
import json
from pathlib import Path
import re
from typing import get_args
import unittest

from marketsrecon import assemble, confidence, export, pagecheck, reconcile, results as rc, schemas, sharedevidence
from marketsrecon.taxonomy import load_taxonomy
from tests.results_support import SyntheticBuilder, json_schema_errors, refreshed, synthetic_results

REPO = Path(__file__).resolve().parents[2]
SCHEMA_PATH = REPO / "src/marketsrecon/results_schema.json"
DOC_PATH = REPO / "docs/RESULTS_CONTRACT.md"
SECRET = "CONFIDENTIAL-CLIENT-QUOTE"


def _display_module_imports(source):
    """Find direct, aliased and relative imports of display-only modules."""
    blocked = {"commentary", "pagecheck"}
    qualified = {f"marketsrecon.{name}" for name in blocked}
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names if alias.name in qualified)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module in qualified or (node.level and module in blocked):
                found.add(module)
            if module == "marketsrecon" or (node.level and not module):
                found.update(alias.name for alias in node.names if alias.name in blocked or alias.name == "*")
    return found


def _replace_where(records, match, **changes):
    return tuple(replace(item, **changes) if match(item) else item for item in records)


def _single_result(file):
    return next(item for item in file.results if len(item.passage_ids) == 1 and item.resolution.status == "resolved" and not item.review_reasons)


def _call_of(file, call_id):
    return next(item for item in file.validated_calls if item.call_id == call_id)


class RoundTripTest(unittest.TestCase):
    def test_file_round_trips_through_json(self):
        file = synthetic_results()
        self.assertEqual(rc.load_results(rc.dumps(file), taxonomy=load_taxonomy()), file)

    def test_synthetic_file_is_valid(self):
        self.assertEqual(rc.results_problems(synthetic_results(), taxonomy=load_taxonomy()), [])

    def test_legacy_removed_page_and_reason_remain_readable(self):
        file = rc.load_results(rc.dumps(synthetic_results()))
        result = next(r for r in file.results if any(reason.code == "page_removed_not_found" for reason in r.review_reasons))
        passage = next(p for p in file.passages if p.passage_id == result.passage_ids[0])
        self.assertEqual((passage.match_basis, passage.page_outcome), ("not_found", "not_found"))
        self.assertTrue(passage.locator.cited_pages)
        self.assertEqual((passage.locator.pages, passage.locator.found_pages), ((), ()))

    def test_serialization_is_stable_and_ordered(self):
        first, second = rc.dumps(synthetic_results()), rc.dumps(synthetic_results())
        self.assertEqual(first, second)
        self.assertTrue(first.endswith("\n"))
        self.assertLess(first.index('"batch"'), first.index('"results"'))

    def test_generated_time_and_attempt_records_do_not_change_the_version(self):
        file = synthetic_results()
        later = replace(file, batch=replace(file.batch, generated_at="2030-01-01T00:00:00Z"))
        other_attempt = replace(later, candidates=tuple(replace(item, model_record=rc.ModelRecordRef("other", 2)) for item in later.candidates))
        self.assertEqual(rc.content_sha256(other_attempt), file.content_sha256)
        self.assertEqual(rc.results_problems(other_attempt, taxonomy=load_taxonomy()), [])


class QualifierContractTest(unittest.TestCase):
    def setUp(self):
        build = SyntheticBuilder()
        document = build.document("qualifiers", "Invented Firm")
        pdf_args = {
            "chunk_id": "pdf:p4-5", "kind": "visual", "locator": "p.5; p.4 - Allocation chart",
            "cited": (5, 4), "region": "Allocation chart", "match_basis": "pdf_read",
            "outcome": "pdf_read", "pages": (5, 4), "found": (), "tier": "none",
        }
        pdf = build.call(document, "Duration", "O", "We are overweight duration.", **pdf_args)
        text = build.call(document, "US Large Cap", "N", "We are neutral on US large caps.")
        for call, (kind, quote, origin) in zip(
            (pdf, text),
            (("maturity", "Use four-year bonds only.", "pdf"), ("scope", "Existing positions only.", "markdown")),
            strict=True,
        ):
            index = len(build.results)
            candidate = build.candidates[index]
            build.candidates[index] = replace(candidate, qualifiers=(schemas.QualifierProposal(kind, quote),))
            qualifier = rc.ValidatedQualifier(
                kind, quote, document.document_version_id, candidate.chunk, origin, candidate.sub_asset_class,
                candidate.view, target_candidate_id=candidate.candidate_id,
                physical_page=4 if origin == "pdf" else None,
                char_span=rc.CharSpan(100, 100 + len(quote)) if origin == "markdown" else None,
            )
            row = build.result(document.firm, candidate.sub_asset_class, candidate.view, [call])
            build.results[index] = replace(row, qualifiers=(qualifier,))
        self.file = build.finish()
        self.pdf, self.text = (row.qualifiers[0] for row in self.file.results)
        self.file = refreshed(replace(self.file, validated_qualifiers=(self.pdf, self.text)))

    def _with(self, qualifier):
        old = self.pdf if qualifier.target_candidate_id == self.pdf.target_candidate_id else self.text
        rows = tuple(replace(row, qualifiers=(qualifier,)) if row.qualifiers == (old,) else row
                     for row in self.file.results)
        return refreshed(replace(self.file, results=rows, validated_qualifiers=tuple(
            qualifier if item == old else item for item in self.file.validated_qualifiers
        )))

    def test_historical_qualifiers_omit_status_fields_and_reload(self):
        for qualifier in (self.pdf, self.text):
            fields = rc.to_plain(qualifier)
            self.assertFalse({"verification_status", "attachment_status", "candidate_cited_pages"} & fields.keys())
        self.assertEqual(rc.load_results(rc.dumps(self.file)), self.file)

    def test_pdf_statuses_round_trip_without_altering_call_evidence(self):
        for status in ("text_verified", "visual_verified", "not_verified", "not_independently_checked"):
            with self.subTest(status=status):
                verified = status in ("text_verified", "visual_verified")
                qualifier = replace(
                    self.pdf, verification_status=status, attachment_status="not_independently_checked",
                    physical_page=4 if verified else None, candidate_cited_pages=(5,),
                )
                changed = self._with(qualifier)
                encoded = rc.dumps(changed)
                self.assertEqual(json_schema_errors(rc.results_json_schema(), json.loads(encoded)), [])
                self.assertEqual(rc.load_results(encoded), changed)
                self.assertEqual(changed.passages, self.file.passages)
                self.assertEqual(changed.results[0].passage_ids, self.file.results[0].passage_ids)
                self.assertNotEqual(changed.results[0].result_version, self.file.results[0].result_version)

    def test_markdown_status_requires_its_text_span(self):
        verified = replace(self.text, verification_status="text_verified", attachment_status="not_independently_checked")
        self.assertEqual(rc.results_problems(self._with(verified)), [])
        for qualifier, message in (
            (replace(verified, char_span=None), "literal span"),
            (replace(verified, verification_status="visual_verified"), "only supports text verification"),
            (replace(verified, candidate_cited_pages=(4,)), "only supports text verification"),
        ):
            with self.subTest(message=message):
                self.assertTrue(any(message in problem for problem in rc.results_problems(self._with(qualifier))))

    def test_unverified_pdf_cannot_hold_a_verified_locator(self):
        pending = replace(self.pdf, verification_status="not_independently_checked", physical_page=None)
        for changes in ({"physical_page": 4}, {"char_span": rc.CharSpan(0, 4)}):
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(rc.ResultsValidationError, "unverified qualifier cannot carry"):
                    rc.validate_results(self._with(replace(pending, **changes)))
        for page in (None, 6):
            with self.subTest(page=page):
                verified = replace(self.pdf, verification_status="visual_verified", physical_page=page)
                with self.assertRaisesRegex(rc.ResultsValidationError, "verified PDF qualifier needs a physical page"):
                    rc.validate_results(self._with(verified))

    def test_candidate_citation_is_an_ordered_in_scope_hint(self):
        for pages, message in (((4, 5), "citation order"), ((5, 5), "citation order"), ((9,), "presented PDF chunk")):
            with self.subTest(pages=pages):
                tampered = replace(self.pdf, verification_status="visual_verified", candidate_cited_pages=pages)
                with self.assertRaisesRegex(rc.ResultsValidationError, message):
                    rc.validate_results(self._with(tampered))

    def test_qualifier_chunk_must_stay_within_its_pdf(self):
        chunk = replace(self.pdf.chunk, pages=(4, 21))
        pending = replace(self.pdf, verification_status="not_verified", physical_page=None, chunk=chunk)
        with self.assertRaisesRegex(rc.ResultsValidationError, "PDF chunk inside its source"):
            rc.validate_results(self._with(pending))


class StrictDecodingTest(unittest.TestCase):
    def setUp(self):
        self.payload = json.loads(rc.dumps(synthetic_results()))

    def _rejects(self, payload, fragment):
        with self.assertRaises(rc.ResultsValidationError) as caught:
            rc.decode(rc.ResultsFile, payload)
        self.assertIn(fragment, str(caught.exception))

    def test_unknown_field(self):
        self.payload["results"][0]["agent_verdict"] = "same"
        self._rejects(self.payload, "unknown field agent_verdict")

    def test_missing_field(self):
        del self.payload["passages"][0]["match_basis"]
        self._rejects(self.payload, "missing field match_basis")

    def test_absence_must_be_an_explicit_null(self):
        del self.payload["results"][0]["decision_ref"]
        self._rejects(self.payload, "missing field decision_ref")

    def test_wrong_scalar_type(self):
        self.payload["results"][0]["confidence"] = "90"
        self._rejects(self.payload, "must be an integer")

    def test_boolean_is_not_an_integer(self):
        self.payload["results"][0]["confidence"] = True
        self._rejects(self.payload, "must be an integer")

    def test_score_out_of_range(self):
        self.payload["results"][0]["confidence"] = 101
        self._rejects(self.payload, "outside the allowed range")

    def test_page_zero_is_rejected(self):
        self.payload["passages"][0]["locator"]["cited_pages"] = [0]
        self._rejects(self.payload, "outside the allowed range")

    def test_value_outside_an_enumeration(self):
        self.payload["passages"][0]["match_basis"] = "guessed"
        self._rejects(self.payload, "not an allowed value")

    def test_checker_fail_cannot_appear_on_a_validated_call(self):
        self.payload["passages"][0]["checker"]["supports_view"] = "fail"
        self._rejects(self.payload, "not an allowed value")

    def test_malformed_identifier(self):
        self.payload["results"][0]["result_id"] = "res_123"
        self._rejects(self.payload, "does not match the required format")

    def test_process_local_integer_id_is_rejected(self):
        # `id(entry)` values are integers. No identifier in the contract can hold one.
        self.payload["results"][0]["lineage"]["primary_call_id"] = 4384739328
        self._rejects(self.payload, "must be a string")

    def test_list_needed(self):
        self.payload["results"][0]["passage_ids"] = "pas_" + "0" * 32
        self._rejects(self.payload, "must be a list")

    def test_duplicate_json_key_rejected(self):
        with self.assertRaises(rc.ResultsValidationError):
            rc.parse_results('{"schema_version": "1.0", "schema_version": "1.0"}')

    def test_non_finite_number_rejected(self):
        with self.assertRaises(rc.ResultsValidationError):
            rc.parse_results('{"a": NaN}')

    def test_invalid_json_rejected_without_echo(self):
        with self.assertRaises(rc.ResultsValidationError) as caught:
            rc.parse_results(f"{{{SECRET}")
        self.assertNotIn(SECRET, str(caught.exception))

    def test_decode_errors_never_echo_values(self):
        self.payload["passages"][0]["match_basis"] = SECRET
        with self.assertRaises(rc.ResultsValidationError) as caught:
            rc.decode(rc.ResultsFile, self.payload)
        self.assertNotIn(SECRET, str(caught.exception))
        self.assertNotIn(SECRET, "".join(caught.exception.problems))


class InconsistentRecordsTest(unittest.TestCase):
    """Each case breaks one rule and must be named, with hashes refreshed so the rule
    itself is what fails."""

    def setUp(self):
        self.file = synthetic_results()
        self.first = self.file.results[0]

    def _problems(self, file, *, refresh=True):
        return rc.results_problems(refreshed(file) if refresh else file, taxonomy=load_taxonomy())

    def _assert_problem(self, file, fragment, *, refresh=True):
        problems = self._problems(file, refresh=refresh)
        self.assertTrue(any(fragment in problem for problem in problems), f"{fragment!r} not in {problems}")

    def _with_result(self, result_id, **changes):
        return replace(self.file, results=_replace_where(self.file.results, lambda r: r.result_id == result_id, **changes))

    def _with_passage(self, passage_id, **changes):
        return replace(self.file, passages=_replace_where(self.file.passages, lambda p: p.passage_id == passage_id, **changes))

    def _passage_with(self, basis):
        return next(item for item in self.file.passages if item.match_basis == basis)

    def test_stale_content_hash(self):
        self._assert_problem(replace(self.file, content_sha256="0" * 64), "content_sha256", refresh=False)

    def test_layout_is_only_allowed_on_extraction_processing(self):
        base = self.file.processing[0]
        for stage in get_args(rc.Stage):
            for layout in (None, "fixed_width", "paragraph", "whole_document"):
                with self.subTest(stage=stage, layout=layout):
                    args = (stage, base.code_commit, base.working_tree_clean, base.implementation_sha256,
                            base.taxonomy_sha256, base.prompt_sha256, base.model_settings, layout)
                    ref = rc.ProcessingRef(rc.processing_id(*args), *args)
                    changed = replace(self.file, processing=(*self.file.processing, ref))
                    problems = self._problems(changed)
                    expected = layout is not None and stage != "extraction"
                    self.assertEqual(any("only extraction may specify" in p for p in problems), expected)

    def test_stale_result_version(self):
        self._assert_problem(self._with_result(self.first.result_id, result_version="ver_" + "1" * 32), "version does not match", refresh=False)

    def test_band_must_follow_confidence(self):
        self._assert_problem(self._with_result(self.first.result_id, band="Low"), "band does not match")

    def test_confidence_must_be_the_primary_calls(self):
        self._assert_problem(self._with_result(self.first.result_id, confidence=91), "confidence must be the primary")

    def test_view_change_breaks_id_and_primary(self):
        problems = self._problems(self._with_result(self.first.result_id, view="U"))
        self.assertTrue(any("view must be the primary" in item for item in problems))
        self.assertTrue(any("id does not match its firm" in item for item in problems))

    def test_review_status_must_follow_reasons(self):
        self._assert_problem(self._with_result(self.first.result_id, review_status="review"), "strongest reason severity")

    def test_info_reason_does_not_flag(self):
        merged = next(item for item in self.file.results if len(item.passage_ids) == 2 and item.review_status == "none")
        self.assertEqual(rc.derive_review_status(merged.review_reasons), "none")

    def test_unregistered_reason(self):
        reason = rc.ReviewReason("made_up", "review", "assembly", "result", None, None, "")
        self._assert_problem(self._with_result(self.first.result_id, review_reasons=(reason,), review_status="review"), "unregistered review reason")

    def test_reason_severity_must_match_registry(self):
        reason = rc.ReviewReason("page_added", "review", "page_check", "result", None, None, "")
        self._assert_problem(self._with_result(self.first.result_id, review_reasons=(reason,), review_status="review"), "differs from the registry")

    def test_judgment_reason_must_name_its_decision(self):
        reason = rc.ReviewReason("arbiter_resolved", "review", "assembly", "result", None, None, "")
        self._assert_problem(self._with_result(self.first.result_id, review_reasons=(reason,), review_status="review"), "must name its decision")

    def test_passage_scope_needs_a_passage_in_this_result(self):
        other = next(item.passage_id for item in self.file.passages if item.passage_id not in self.first.passage_ids)
        reason = rc.ReviewReason("page_added", "info", "page_check", "passage", other, None, "")
        self._assert_problem(self._with_result(self.first.result_id, review_reasons=(reason,)), "outside this result")

    def test_row_origin_must_follow_passages(self):
        self._assert_problem(self._with_result(self.first.result_id, evidence_origin="both"), "row evidence origin")

    def test_first_passage_must_be_the_primary(self):
        merged = next(item for item in self.file.results if len(item.passage_ids) == 2)
        self._assert_problem(self._with_result(merged.result_id, passage_ids=tuple(reversed(merged.passage_ids))), "first passage must belong to the primary")

    def test_taxonomy_label_must_be_locked(self):
        self._assert_problem(self._with_result(self.first.result_id, sub_asset_class="Invented Leaf"), "not a locked taxonomy leaf")

    def test_taxonomy_fields_must_be_the_locked_ones(self):
        self._assert_problem(self._with_result(self.first.result_id, asset_class="Invented"), "differ from the locked leaf")

    def test_ordinals_have_no_gaps(self):
        self._assert_problem(self._with_result(self.first.result_id, output_ordinal=99), "ordinals")

    def test_firm_key_must_follow_firm(self):
        self._assert_problem(self._with_result(self.first.result_id, firm_key="other"), "firm key")

    def test_passage_from_another_firm(self):
        document = self.file.documents[-1]
        passage = next(item for item in self.file.passages if item.document_version_id != document.document_version_id)
        problems = self._problems(self._with_passage(passage.passage_id, document_version_id=document.document_version_id, source_title=document.title))
        self.assertTrue(any("another firm" in item or "differs from its candidate" in item for item in problems))

    def test_contributing_calls_must_be_the_passages_calls(self):
        extra = next(call.call_id for call in self.file.validated_calls if call.call_id not in self.first.lineage.contributing_call_ids)
        lineage = replace(self.first.lineage, contributing_call_ids=(*self.first.lineage.contributing_call_ids, extra))
        self._assert_problem(self._with_result(self.first.result_id, lineage=lineage), "contributing calls must be exactly")

    def test_several_calls_need_a_merge_decision(self):
        merged = next(item for item in self.file.results if len(item.passage_ids) == 2)
        lineage = replace(merged.lineage, decision_ids=())
        reasons = tuple(item for item in merged.review_reasons if item.decision_id is None)
        self._assert_problem(self._with_result(merged.result_id, lineage=lineage, review_reasons=reasons, review_status=rc.derive_review_status(reasons)),
                             "need a merge decision")

    def test_call_on_another_leaf_needs_a_near_leaf_decision(self):
        near = next(item for item in self.file.results if any(d for d in item.lineage.decision_ids
                    if next(x for x in self.file.decisions if x.decision_id == d).kind == "reconcile_near_leaf_supersede"))
        other = next(item for item in self.file.decisions if item.kind == "reconcile_exact_merge")
        lineage = replace(near.lineage, decision_ids=(other.decision_id,))
        problems = self._problems(self._with_result(near.result_id, lineage=lineage, review_reasons=(), review_status="none"))
        self.assertTrue(any("near-leaf decision" in item for item in problems))
        self.assertTrue(any("near-leaf supersede" in item for item in problems))

    def test_displaced_call_cannot_also_contribute(self):
        kept = next(item for item in self.file.results if item.lineage.displaced_call_ids)
        lineage = replace(kept.lineage, displaced_call_ids=kept.lineage.contributing_call_ids)
        self._assert_problem(self._with_result(kept.result_id, lineage=lineage), "both contribute and be displaced")

    def test_call_cannot_contribute_to_two_results(self):
        second = self.file.results[1]
        lineage = replace(second.lineage, contributing_call_ids=(*second.lineage.contributing_call_ids, self.first.lineage.primary_call_id))
        self._assert_problem(self._with_result(second.result_id, lineage=lineage), "contributes to more than one result")

    def test_unknown_decision_in_lineage(self):
        lineage = replace(self.first.lineage, decision_ids=("dec_" + "9" * 32,))
        self._assert_problem(self._with_result(self.first.result_id, lineage=lineage), "unknown decision")

    def test_unknown_processing_reference(self):
        lineage = replace(self.first.lineage, processing_ids=("prc_" + "9" * 32,))
        self._assert_problem(self._with_result(self.first.result_id, lineage=lineage), "unknown processing reference")

    def test_unresolved_status_needs_a_decision_and_reason(self):
        problems = self._problems(self._with_result(self.first.result_id, resolution=rc.Resolution("unresolved", ())))
        self.assertTrue(any("unresolved status and its decisions" in item for item in problems))
        self.assertTrue(any("unresolved review reason" in item for item in problems))

    def test_resolved_result_cannot_hold_an_open_call(self):
        open_result = next(item for item in self.file.results if item.resolution.status == "unresolved")
        lineage = replace(open_result.lineage, decision_ids=())
        problems = self._problems(self._with_result(open_result.result_id, resolution=rc.Resolution("resolved", ()), lineage=lineage, review_reasons=(), review_status="none"))
        self.assertTrue(any("left open by a decision" in item for item in problems))

    def test_unresolved_decision_needs_two_members(self):
        decision = next(item for item in self.file.decisions if item.kind == "reconcile_near_leaf_needs_human")
        changed = replace(decision, members=decision.members[:1])
        file = replace(self.file, decisions=_replace_where(self.file.decisions, lambda d: d is decision, members=changed.members))
        self._assert_problem(file, "at least two members")

    def test_decision_role_must_fit_kind(self):
        decision = next(item for item in self.file.decisions if item.kind == "reconcile_exact_merge")
        members = (replace(decision.members[0], role="superseded"), decision.members[1])
        file = replace(self.file, decisions=_replace_where(self.file.decisions, lambda d: d is decision, members=members))
        self._assert_problem(file, "role does not fit")

    def test_decision_needs_one_winner(self):
        decision = next(item for item in self.file.decisions if item.kind == "reconcile_exact_merge")
        members = tuple(replace(item, role="merged") for item in decision.members)
        file = replace(self.file, decisions=_replace_where(self.file.decisions, lambda d: d is decision, members=members))
        self._assert_problem(file, "exactly one winner and at least one other member")

    def test_decision_stage_must_fit_kind(self):
        decision = next(item for item in self.file.decisions if item.kind == "reconcile_exact_merge")
        file = replace(self.file, decisions=_replace_where(self.file.decisions, lambda d: d is decision, stage="assembly"))
        self._assert_problem(file, "stage does not fit")

    def test_tampered_decision_id(self):
        decision = self.file.decisions[0]
        file = replace(self.file, decisions=_replace_where(self.file.decisions, lambda d: d is decision, verdict="distinct_claims"))
        self._assert_problem(file, "id does not match its content")

    def test_duplicate_ids(self):
        file = replace(self.file, passages=(*self.file.passages, self.file.passages[0]))
        self._assert_problem(file, "appears more than once")

    def test_every_candidate_is_accounted_for(self):
        failure = next(item for item in self.file.failures if item.reason_code == "quote_not_found")
        file = replace(self.file, failures=tuple(item for item in self.file.failures if item is not failure))
        self._assert_problem(file, "neither in a result nor a failure row")

    def test_failure_retained_evidence_must_stay_in_the_result(self):
        failure = next(item for item in self.file.failures if item.reason_code == "superseded_by_reconcile")
        file = replace(self.file, failures=_replace_where(self.file.failures, lambda f: f is failure, evidence_retained=True))
        self._assert_problem(file, "retained evidence must stay")

    def test_failure_scope_must_fit_code(self):
        failure = next(item for item in self.file.failures if item.reason_code == "json_parse_error")
        code_changed = replace(failure, scope="candidate")
        file = replace(self.file, failures=_replace_where(self.file.failures, lambda f: f is failure, scope=code_changed.scope))
        self._assert_problem(file, "scope does not fit")

    def test_hard_failure_has_no_validated_call(self):
        failure = next(item for item in self.file.failures if item.reason_code == "quote_not_found")
        file = replace(self.file, failures=_replace_where(self.file.failures, lambda f: f is failure, call_id=self.file.validated_calls[0].call_id))
        self._assert_problem(file, "has no validated call")

    def test_unregistered_failure_code(self):
        failure = self.file.failures[0]
        file = replace(self.file, failures=_replace_where(self.file.failures, lambda f: f is failure, reason_code="made_up"))
        self._assert_problem(file, "unregistered failure reason")

    def test_reconcile_failure_names_its_decision(self):
        failure = next(item for item in self.file.failures if item.reason_code == "merged_by_reconcile")
        file = replace(self.file, failures=_replace_where(self.file.failures, lambda f: f is failure, decision_id=None))
        self._assert_problem(file, "names its decision")

    def test_inferred_call_must_record_its_cap(self):
        call = next(item for item in self.file.validated_calls if "inferred" in item.score_caps)
        file = replace(self.file, validated_calls=_replace_where(self.file.validated_calls, lambda c: c is call, score_caps=()))
        self._assert_problem(file, "score caps do not follow")

    def test_capped_score_stays_below_high(self):
        call = next(item for item in self.file.validated_calls if "inferred" in item.score_caps)
        file = replace(self.file, validated_calls=_replace_where(self.file.validated_calls, lambda c: c is call, confidence=80, band="High"))
        self._assert_problem(file, "capped score")

    def test_call_review_status_follows_the_rule(self):
        call = self.file.validated_calls[0]
        file = replace(self.file, validated_calls=_replace_where(self.file.validated_calls, lambda c: c is call, review_status="review"))
        self._assert_problem(file, "does not follow the review rule")

    def test_document_id_is_bound_to_its_hashes(self):
        document = self.file.documents[0]
        file = replace(self.file, documents=_replace_where(self.file.documents, lambda d: d is document, pdf_sha256="1" * 64))
        self._assert_problem(file, "source and content hashes")

    def test_candidate_id_is_bound_to_its_content(self):
        candidate = self.file.candidates[0]
        file = replace(self.file, candidates=_replace_where(self.file.candidates, lambda c: c is candidate, view="U"))
        self._assert_problem(file, "id does not match its content")

    def test_batch_id_is_bound_to_its_documents(self):
        self._assert_problem(replace(self.file, batch=replace(self.file.batch, label="other")), "batch id")

    def test_unsupported_schema_version_rejected_at_decode(self):
        payload = json.loads(rc.dumps(self.file))
        payload["schema_version"] = "2.0"
        with self.assertRaises(rc.ResultsValidationError):
            rc.decode(rc.ResultsFile, payload)


class ValidationMessagesTest(unittest.TestCase):
    def test_cross_record_problems_never_echo_client_text(self):
        file = synthetic_results()
        result = file.results[0]
        tampered = replace(file, results=_replace_where(
            file.results, lambda r: r is result, band="Low", firm=SECRET,
            display=replace(result.display, reviewer_notes=SECRET),
        ))
        problems = rc.results_problems(refreshed(tampered), taxonomy=load_taxonomy())
        self.assertTrue(problems)
        self.assertNotIn(SECRET, " ".join(problems))


class PassageRulesTest(unittest.TestCase):
    """Pages, match basis and outcome must agree, and nothing reads wording."""

    def setUp(self):
        self.file = synthetic_results()

    def _with(self, basis, **locator_and_passage):
        passage = next(item for item in self.file.passages if item.match_basis == basis)
        locator_fields = {name: locator_and_passage.pop(name) for name in list(locator_and_passage) if name in ("cited_pages", "pages", "found_pages")}
        return replace(passage, locator=replace(passage.locator, **locator_fields), **locator_and_passage)

    def test_every_basis_appears_and_passes(self):
        for passage in self.file.passages:
            self.assertEqual(rc.locator_problems(passage), [])
        self.assertLessEqual({"whole_page", "columns", "pdf_read", "unverified", "not_found"}, {p.match_basis for p in self.file.passages})

    def test_whole_page_needs_one_found_page(self):
        self.assertTrue(rc.locator_problems(self._with("whole_page", pages=(3, 4), found_pages=(3, 4))))

    def test_columns_needs_one_found_page(self):
        self.assertTrue(rc.locator_problems(self._with("columns", pages=(), found_pages=())))

    def test_confirmed_page_must_equal_cited(self):
        self.assertTrue(rc.locator_problems(self._with("whole_page", cited_pages=(9,))))

    def test_corrected_page_must_differ(self):
        self.assertTrue(rc.locator_problems(self._with("whole_page", page_outcome="corrected")))

    def test_added_page_has_no_cited_page(self):
        self.assertTrue(rc.locator_problems(self._with("columns", cited_pages=(1,))))

    def test_pdf_read_keeps_cited_pages(self):
        self.assertTrue(rc.locator_problems(self._with("pdf_read", pages=(), cited_pages=())))

    def test_pdf_origin_and_pdf_read_go_together(self):
        self.assertTrue(rc.locator_problems(self._with("pdf_read", evidence_origin="markdown")))
        self.assertTrue(rc.locator_problems(self._with("whole_page", evidence_origin="pdf")))
        self.assertTrue(rc.locator_problems(self._with("unverified", evidence_origin="pdf", page_outcome="no_pdf")))

    def test_unverified_keeps_the_claim_and_finds_nothing(self):
        self.assertTrue(rc.locator_problems(self._with("unverified", found_pages=(3,))))

    def test_not_found_has_no_page(self):
        self.assertTrue(rc.locator_problems(self._with("not_found", pages=(3,))))

    def test_unverified_not_found_requires_a_cited_page_and_no_found_pages(self):
        passage = self._with("unverified", page_outcome="not_found", cited_pages=(3,), pages=(3,))
        self.assertEqual(rc.locator_problems(passage), [])
        for pages in ({"cited_pages": (), "pages": ()}, {"pages": (4,)}, {"found_pages": (3,)}):
            with self.subTest(pages=pages):
                self.assertTrue(rc.locator_problems(replace(passage, locator=replace(passage.locator, **pages))))

    def test_unverified_not_found_needs_a_pdf(self):
        build = SyntheticBuilder()
        doc = build.document("synthetic", "Example Firm", pdf=False)
        call = build.call(doc, "Duration", "O", "Synthetic positive duration stance.",
                          match_basis="unverified", outcome="not_found", found=())
        build.result(doc.firm, "Duration", "O", [call])
        file = build.finish()
        with self.assertRaisesRegex(rc.ResultsValidationError, "a page-checked passage needs a PDF"):
            rc.load_results(rc.dumps(file))

    def test_ambiguous_needs_several_found_pages(self):
        passage = self._with("not_found", match_basis="ambiguous", page_outcome="ambiguous", found_pages=(3,))
        self.assertTrue(rc.locator_problems(passage))
        self.assertEqual(rc.locator_problems(replace(passage, locator=replace(passage.locator, found_pages=(3, 4)))), [])

    def test_empty_character_span_rejected(self):
        passage = next(item for item in self.file.passages if item.match_basis == "whole_page")
        self.assertTrue(rc.locator_problems(replace(passage, locator=replace(passage.locator, char_span=rc.CharSpan(5, 5)))))

    def test_pdf_read_page_must_be_flagged(self):
        document = next(item for item in self.file.documents if item.flagged_pages)
        file = replace(self.file, documents=_replace_where(self.file.documents, lambda d: d is document, flagged_pages=(5,)))
        problems = rc.results_problems(refreshed(file))
        self.assertTrue(any("not flagged for reading" in item for item in problems))

    def test_every_page_outcome_and_basis_is_exercised(self):
        self.assertEqual({p.match_basis for p in self.file.passages}, set(get_args(rc.MatchBasis)))
        self.assertEqual({p.page_outcome for p in self.file.passages}, set(get_args(rc.PageOutcome)))

    def test_checker_rules(self):
        passage = next(item for item in self.file.passages if item.checker.status == "confirmed")
        self.assertTrue(rc.checker_problems(replace(passage, checker=replace(passage.checker, supports_view="unclear"))))
        self.assertTrue(rc.checker_problems(replace(passage, checker=replace(passage.checker, status="off"))))
        self.assertTrue(rc.checker_problems(replace(passage, checker=replace(passage.checker, status="unclear"))))

    def test_row_origin_derivation(self):
        self.assertEqual(rc.derive_row_origin(["pdf", "pdf"]), "pdf")
        self.assertEqual(rc.derive_row_origin(["pdf", "markdown"]), "both")
        self.assertEqual(rc.derive_row_origin(["markdown"]), "markdown")
        self.assertEqual(rc.derive_row_origin([]), "markdown")


class LocatorWordingTest(unittest.TestCase):
    """The contract replaces every read of pages from locator wording."""

    def test_the_defect_the_structured_fields_replace(self):
        # Today's loose reader takes the index name for a page; the intake parser does not.
        self.assertEqual(confidence._cited_page("S&P 500 table"), 500)
        self.assertEqual(pagecheck.cited_pages("S&P 500 table"), ())
        self.assertEqual(pagecheck.strip_page("S&P 500 table"), "S&P 500 table")

    def test_a_locator_naming_no_page_has_no_page_in_the_contract(self):
        file = synthetic_results()
        passage = next(item for item in file.passages if item.locator.region_label == "S&P 500 table")
        self.assertEqual(passage.locator.cited_pages, ())
        self.assertEqual(passage.locator.pages, ())
        self.assertEqual(passage.locator.display, "S&P 500 table")
        candidate = next(item for item in file.candidates if item.candidate_id == _call_of(file, passage.call_id).candidate_id)
        self.assertEqual(candidate.locator_text, "S&P 500 table")
        self.assertEqual(candidate.cited_pages, ())
        self.assertEqual(rc.locator_problems(passage), [])

    def test_results_module_never_reads_display_wording(self):
        source = (REPO / "src/marketsrecon/results.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        self.assertFalse(_display_module_imports(source))
        display_only = {
            "locator_text", "display", "display_before_check", "display_text", "reviewer_notes", "full_commentary",
            "verbatim_evidence", "message", "source_display", "date_display", "rule_detail", "note",
        }
        read = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
        self.assertFalse(read & display_only, "results.py must not read display-only fields")

    def test_display_import_guard_catches_import_forms(self):
        for source in ("import marketsrecon.pagecheck as pc", "from marketsrecon import pagecheck as pc",
                       "from marketsrecon.commentary import render as render_text", "from . import commentary as c",
                       "from .pagecheck import strip_page", "from marketsrecon import *"):
            with self.subTest(source=source):
                self.assertTrue(_display_module_imports(source))
        self.assertFalse(_display_module_imports("from marketsrecon import results as rc"))

    def test_no_contract_field_carries_a_page_only_in_wording(self):
        names = {item.name for item in fields(rc.Locator)}
        self.assertLessEqual({"cited_pages", "pages", "found_pages", "region_label", "char_span"}, names)
        for name in ("cited_pages", "pages", "found_pages"):
            self.assertTrue(rc.Locator.__dataclass_fields__[name].type.startswith("tuple[Page"))


class IdentifierTest(unittest.TestCase):
    QUOTE = ("We prefer emerging markets.",)

    def test_ids_are_deterministic_and_prefixed(self):
        first = rc.candidate_id("doc_x", "char:0-10", "Duration", "O", self.QUOTE, 0)
        self.assertEqual(first, rc.candidate_id("doc_x", "char:0-10", "Duration", "O", self.QUOTE, 0))
        self.assertRegex(first, r"^can_[0-9a-f]{32}$")

    def test_spacing_and_typography_do_not_change_identity(self):
        plain = rc.candidate_id("doc_x", "c", "Duration", "O", ("We don't like it.",), 0)
        curly = rc.candidate_id("doc_x", "c", "Duration", "O", ("We  don’t\nlike it.",), 0)
        self.assertEqual(plain, curly)

    def test_each_identity_input_changes_the_candidate_id(self):
        base = rc.candidate_id("doc_x", "c", "Duration", "O", self.QUOTE, 0)
        for changed in (
            rc.candidate_id("doc_y", "c", "Duration", "O", self.QUOTE, 0),
            rc.candidate_id("doc_x", "d", "Duration", "O", self.QUOTE, 0),
            rc.candidate_id("doc_x", "c", "Long-Dated Bonds", "O", self.QUOTE, 0),
            rc.candidate_id("doc_x", "c", "Duration", "U", self.QUOTE, 0),
            rc.candidate_id("doc_x", "c", "Duration", "O", ("A different sentence.",), 0),
            rc.candidate_id("doc_x", "c", "Duration", "O", self.QUOTE, 1),
        ):
            self.assertNotEqual(changed, base)

    def test_document_version_changes_with_either_file(self):
        base = rc.document_version_id("s", "a" * 64, "b" * 64)
        self.assertNotEqual(base, rc.document_version_id("s", "c" * 64, "b" * 64))
        self.assertNotEqual(base, rc.document_version_id("s", "a" * 64, None))
        self.assertNotEqual(base, rc.document_version_id("t", "a" * 64, "b" * 64))

    def test_evidence_key_is_shared_across_calls_on_the_same_text(self):
        self.assertEqual(rc.evidence_key("a", "b", self.QUOTE), rc.evidence_key("a", "b", ("We  prefer emerging markets.",)))
        self.assertNotEqual(rc.evidence_key("a", "b", self.QUOTE), rc.evidence_key("a", None, self.QUOTE))
        self.assertNotEqual(rc.evidence_key("a", "b", self.QUOTE), rc.evidence_key("c", "b", self.QUOTE))

    def test_evidence_key_survives_a_changed_source_id(self):
        build = SyntheticBuilder()
        old = build.document("same", "Example", pdf=False)
        new_source = "new-source-id"
        new = replace(old, source_id=new_source, document_version_id=rc.document_version_id(new_source, old.source_sha256, old.pdf_sha256))
        first = build.call(old, "Duration", "O", self.QUOTE[0])
        second = build.call(new, "Duration", "O", self.QUOTE[0])
        old_passage, new_passage = build.passages[-2:]
        self.assertNotEqual(old.document_version_id, new.document_version_id)
        self.assertNotEqual(first.passage_id, second.passage_id)
        self.assertEqual(old_passage.evidence_key, new_passage.evidence_key)

    def test_a_changed_number_makes_a_new_identity(self):
        first = rc.candidate_id("doc_x", "c", "Duration", "O", ("A 3-5% rise in yields",), 0)
        second = rc.candidate_id("doc_x", "c", "Duration", "O", ("A 35% rise in yields",), 0)
        self.assertNotEqual(first, second)

    def test_a_punctuation_only_span_still_counts(self):
        self.assertEqual(rc.normalized_spans(["--"]), ["--"])
        self.assertEqual(rc.normalized_spans(["   "]), [])

    def test_result_id_changes_exactly_with_view_leaf_and_calls(self):
        base = rc.result_id("firm", "Duration", "O", ["cal_a", "cal_b"])
        self.assertEqual(base, rc.result_id("firm", "Duration", "O", ["cal_b", "cal_a"]))
        self.assertNotEqual(base, rc.result_id("firm", "Duration", "U", ["cal_a", "cal_b"]))
        self.assertNotEqual(base, rc.result_id("firm", "Long-Dated Bonds", "O", ["cal_a", "cal_b"]))
        self.assertNotEqual(base, rc.result_id("firm", "Duration", "O", ["cal_a"]))
        self.assertNotEqual(base, rc.result_id("firm", "Duration", "O", ["cal_a", "cal_b", "cal_c"]))

    def test_decision_id_ignores_member_order_and_model_wording(self):
        members = [("winner", ["cal_a"]), ("merged", ["cal_b", "cal_c"])]
        reordered = [("merged", ["cal_c", "cal_b"]), ("winner", ["cal_a"])]
        self.assertEqual(rc.decision_id("exact_scope", "reconcile_exact_merge", members), rc.decision_id("exact_scope", "reconcile_exact_merge", reordered))
        self.assertNotEqual(rc.decision_id("exact_scope", "reconcile_exact_merge", members), rc.decision_id("exact_scope", "reconcile_exact_merge", members, verdict="same_claim"))

    def test_batch_id_ignores_document_order(self):
        self.assertEqual(rc.batch_id("run", ["doc_a", "doc_b"]), rc.batch_id("run", ["doc_b", "doc_a"]))
        self.assertNotEqual(rc.batch_id("run", ["doc_a"]), rc.batch_id("other", ["doc_a"]))

    def test_reasoning_and_locator_wording_keep_the_result_id(self):
        file = synthetic_results()
        target = file.candidates[0]
        changed = replace(file, candidates=_replace_where(file.candidates, lambda c: c is target, reasoning="reworded", locator_text="p. 3"))
        self.assertEqual(rc.results_problems(refreshed(changed)), [])
        self.assertEqual([r.result_id for r in refreshed(changed).results], [r.result_id for r in file.results])

    def test_version_moves_when_authoritative_content_changes_but_id_stands(self):
        file = synthetic_results()
        result = file.results[0]
        passages = {p.passage_id: p for p in file.passages}
        calls = {c.call_id: c for c in file.validated_calls}
        candidates = {c.candidate_id: c for c in file.candidates}
        primary = passages[result.passage_ids[0]]
        for changed in (
            replace(primary, checker=replace(primary.checker, status="unclear", supports_view="unclear")),
            replace(primary, locator=replace(primary.locator, pages=(9,))),
            replace(primary, locator=replace(primary.locator, cited_pages=(9,))),
            replace(primary, locator=replace(primary.locator, char_span=rc.CharSpan(1, 5))),
            replace(primary, match_basis="columns"),
            replace(primary, evidence_kind="table"),
        ):
            self.assertNotEqual(rc.result_version(result, {**passages, primary.passage_id: changed}, calls, candidates), result.result_version)
        self.assertNotEqual(rc.result_version(replace(result, confidence=70), passages, calls, candidates), result.result_version)
        self.assertEqual(replace(result, confidence=70).result_id, result.result_id)

    def test_version_covers_a_retained_calls_score(self):
        file = synthetic_results()
        result = next(r for r in file.results if len(r.passage_ids) == 2)
        passages = {p.passage_id: p for p in file.passages}
        calls = {c.call_id: c for c in file.validated_calls}
        candidates = {c.candidate_id: c for c in file.candidates}
        retained = result.lineage.contributing_call_ids[1]
        changed = {**calls, retained: replace(calls[retained], confidence=1)}
        self.assertNotEqual(rc.result_version(result, passages, changed, candidates), result.result_version)

    def test_version_changes_for_normalization_equivalent_evidence_text(self):
        file = synthetic_results()
        result = file.results[0]
        passage = next(p for p in file.passages if p.passage_id == result.passage_ids[0])
        call = next(c for c in file.validated_calls if c.call_id == passage.call_id)
        candidate = next(c for c in file.candidates if c.candidate_id == call.candidate_id)
        spans = (passage.spans[0] + " ", *passage.spans[1:])
        self.assertEqual(rc.normalized_spans(spans), rc.normalized_spans(passage.spans))
        changed = replace(file,
            passages=_replace_where(file.passages, lambda p: p is passage, spans=spans),
            candidates=_replace_where(file.candidates, lambda c: c is candidate, evidence_spans=spans))
        changed = refreshed(changed)
        self.assertEqual(rc.results_problems(changed), [])
        self.assertEqual(changed.results[0].result_id, result.result_id)
        self.assertNotEqual(changed.results[0].result_version, result.result_version)

    def test_version_ignores_display_ordering_and_the_overlay_reference(self):
        file = synthetic_results()
        result = file.results[0]
        passages = {p.passage_id: p for p in file.passages}
        calls = {c.call_id: c for c in file.validated_calls}
        candidates = {c.candidate_id: c for c in file.candidates}
        for changed in (
            replace(result, display=replace(result.display, reviewer_notes="reworded")),
            replace(result, output_ordinal=50),
            replace(result, decision_ref=rc.DecisionRef("decisions.jsonl", "overlay-1")),
            replace(result, lineage=replace(result.lineage, processing_ids=())),
        ):
            self.assertEqual(rc.result_version(changed, passages, calls, candidates), result.result_version)

    def test_process_local_ids_cannot_reach_the_contract(self):
        file = synthetic_results()
        text = rc.dumps(file)
        for name in ("entry_id", "row_id", "cluster_id"):
            self.assertNotIn(f'"{name}"', text)
        schema = SCHEMA_PATH.read_text(encoding="utf-8")
        for name in ("entry_id", "row_id", "cluster_id"):
            self.assertNotIn(f'"{name}"', schema)


class ResolutionTest(unittest.TestCase):
    def setUp(self):
        self.file = synthetic_results()

    def test_unresolved_results_are_flagged(self):
        for result in self.file.results:
            if result.resolution.status == "unresolved":
                self.assertNotEqual(result.review_status, "none")

    def test_a_failed_near_leaf_cluster_flags_with_no_note(self):
        result = next(r for r in self.file.results if any(x.code == "near_leaf_needs_human" for x in r.review_reasons))
        self.assertEqual(result.review_status, "review")
        self.assertEqual(result.review_reasons[0].display_text, "")
        self.assertEqual(rc.REVIEW_REASONS["near_leaf_needs_human"].severity, "review")

    def test_shared_evidence_failure_is_an_open_judgment(self):
        self.assertIn("assembly_shared_evidence_failed", rc.UNRESOLVED_DECISION_KINDS)
        self.assertIn("shared_evidence_unranked", rc.UNRESOLVED_REASON_CODES)


class LineageShapeTest(unittest.TestCase):
    def setUp(self):
        self.file = synthetic_results()

    def _result_with(self, kind):
        decisions = {d.decision_id: d for d in self.file.decisions}
        return next(r for r in self.file.results if any(decisions[item].kind == kind for item in r.lineage.decision_ids))

    def test_same_view_merge_keeps_every_passage(self):
        result = self._result_with("reconcile_exact_merge")
        self.assertEqual(len(result.lineage.contributing_call_ids), 2)
        self.assertEqual(result.lineage.displaced_call_ids, ())
        self.assertEqual(len(result.passage_ids), 2)

    def test_near_leaf_supersede_keeps_the_other_views_passage(self):
        result = self._result_with("reconcile_near_leaf_supersede")
        calls = {c.call_id: c for c in self.file.validated_calls}
        candidates = {c.candidate_id: c for c in self.file.candidates}
        views = {candidates[calls[item].candidate_id].view for item in result.lineage.contributing_call_ids}
        self.assertEqual(views, {"O", "U"})
        leaves = {candidates[calls[item].candidate_id].sub_asset_class for item in result.lineage.contributing_call_ids}
        self.assertEqual(leaves, {"Duration", "Long-Dated Bonds"})

    def test_precedence_displaces_the_loser_without_its_passage(self):
        result = self._result_with("reconcile_exact_precedence")
        self.assertEqual(len(result.lineage.displaced_call_ids), 1)
        self.assertEqual(len(result.passage_ids), 1)

    def test_retained_failure_points_at_the_result_that_keeps_the_evidence(self):
        retained = [f for f in self.file.failures if f.evidence_retained]
        self.assertTrue(retained)
        results = {r.result_id: r for r in self.file.results}
        for failure in retained:
            self.assertIn(failure.call_id, results[failure.related_result_id].lineage.contributing_call_ids)

    def test_every_call_reaches_a_result_or_a_failure(self):
        self.assertEqual(rc._accounting_problems(self.file, rc._Context(self.file)), [])


class OrderingTest(unittest.TestCase):
    def setUp(self):
        self.file = synthetic_results()

    def test_firm_order_is_by_normalized_firm_then_row_order(self):
        ordered = rc.results_by_firm(self.file)
        self.assertEqual([r.firm_key for r in ordered], sorted(r.firm_key for r in ordered))
        alpha = [r.output_ordinal for r in ordered if r.firm_key == "alpha asset management"]
        self.assertEqual(alpha, sorted(alpha))

    def test_firm_spelling_variants_group_together(self):
        result = self.file.results[0]
        variant = replace(result, firm="BETA  PARTNERS.", firm_key=rc.normalize_firm("BETA  PARTNERS."), output_ordinal=99)
        changed = replace(self.file, results=(*self.file.results, variant))
        keys = [item.firm_key for item in rc.results_by_firm(changed)]
        positions = [index for index, key in enumerate(keys) if key == result.firm_key]
        self.assertEqual(positions, list(range(positions[0], positions[0] + len(positions))))
        self.assertEqual(rc.results_by_firm(changed)[positions[-1]].firm, "BETA  PARTNERS.")

    def test_call_order_is_todays_row_order(self):
        self.assertEqual([r.output_ordinal for r in rc.results_by_call(self.file)], list(range(len(self.file.results))))

    def test_document_grouping_lists_a_merged_result_under_each_document(self):
        grouped = rc.results_by_document(self.file)
        merged = next(r for r in self.file.results if len(r.passage_ids) == 2 and r.sub_asset_class == "Emerging Markets Equities")
        holders = [doc for doc, items in grouped.items() if merged in items]
        self.assertEqual(len(holders), 2)
        self.assertEqual(set(grouped), {d.document_version_id for d in self.file.documents})


class DecisionTargetTest(unittest.TestCase):
    """Approved 2026-10-31: analyst decisions reference the batch, result id and version."""

    def setUp(self):
        self.file = synthetic_results()
        self.target = rc.decision_target(self.file, self.file.results[0])
        self.payload = rc.to_plain(self.target)

    def test_target_holds_the_batch_the_id_and_the_version(self):
        self.assertEqual(self.target.batch_id, self.file.batch.batch_id)
        self.assertEqual(self.target.result_id, self.file.results[0].result_id)
        self.assertEqual(self.target.result_version, self.file.results[0].result_version)
        self.assertEqual({item.name for item in fields(rc.DecisionTarget)}, {"batch_id", "result_id", "result_version"})

    def test_target_round_trips(self):
        self.assertEqual(rc.decode(rc.DecisionTarget, self.payload), self.target)

    def test_every_part_is_required(self):
        for name in self.payload:
            incomplete = {key: value for key, value in self.payload.items() if key != name}
            with self.subTest(missing=name), self.assertRaises(rc.ResultsValidationError):
                rc.decode(rc.DecisionTarget, incomplete)

    def test_a_shortened_or_mismatched_id_is_rejected(self):
        for name in self.payload:
            with self.subTest(field=name), self.assertRaises(rc.ResultsValidationError):
                rc.decode(rc.DecisionTarget, {**self.payload, name: self.payload[name][:12]})
        with self.assertRaises(rc.ResultsValidationError):
            rc.decode(rc.DecisionTarget, {**self.payload, "result_id": self.payload["result_version"]})

    def test_a_label_cannot_stand_in_for_an_id(self):
        label = rc.result_labels(self.file)[self.target.result_id]
        with self.assertRaises(rc.ResultsValidationError):
            rc.decode(rc.DecisionTarget, {**self.payload, "result_id": label})

    def test_a_target_defines_no_action(self):
        with self.assertRaises(rc.ResultsValidationError):
            rc.decode(rc.DecisionTarget, {**self.payload, "action": "approve"})

    def test_the_batch_tells_two_runs_of_one_result_apart(self):
        # The same content in another batch keeps its result id and version.
        documents = [d.document_version_id for d in self.file.documents]
        other = replace(self.file, batch=rc.Batch(rc.batch_id("another-run", documents), "another-run", self.file.batch.generated_at))
        first, second = rc.decision_target(self.file, self.file.results[0]), rc.decision_target(other, other.results[0])
        self.assertEqual(first.result_id, second.result_id)
        self.assertEqual(first.result_version, second.result_version)
        self.assertNotEqual(first, second)

    def test_a_changed_result_gives_a_different_target(self):
        changed = refreshed(replace(self.file, results=_replace_where(self.file.results, lambda r: r is self.file.results[0], band="Low", confidence=40)))
        self.assertEqual(rc.decision_target(changed, changed.results[0]).result_id, self.target.result_id)
        self.assertNotEqual(rc.decision_target(changed, changed.results[0]), self.target)

    def test_target_rejects_a_result_absent_from_the_file(self):
        other = replace(self.file, results=self.file.results[1:])
        with self.assertRaisesRegex(rc.ResultsValidationError, "must belong to the results file"):
            rc.decision_target(other, self.file.results[0])

    def test_target_rejects_a_stale_version_of_a_current_result(self):
        changed = refreshed(replace(self.file, results=_replace_where(
            self.file.results, lambda r: r is self.file.results[0], band="Low", confidence=40)))
        with self.assertRaisesRegex(rc.ResultsValidationError, "must belong to the results file"):
            rc.decision_target(changed, self.file.results[0])


class DisplayLabelTest(unittest.TestCase):
    def setUp(self):
        self.file = synthetic_results()
        self.labels = rc.result_labels(self.file)

    def test_every_result_has_one_distinct_label(self):
        self.assertEqual(set(self.labels), {r.result_id for r in self.file.results})
        self.assertEqual(len(set(self.labels.values())), len(self.file.results))

    def test_label_reads_firm_leaf_and_view(self):
        first = self.file.results[0]
        self.assertEqual(self.labels[first.result_id], "Beta Partners / US Large Cap / Overweight")

    def test_rows_that_read_alike_are_numbered_in_row_order(self):
        historical = synthetic_results(historical=True)
        labels = rc.result_labels(historical)
        alike = [r for r in rc.results_by_call(historical) if r.firm == "Alpha Asset Management" and r.sub_asset_class == "Long-Dated Bonds" and r.view == "O"]
        self.assertGreater(len(alike), 1)
        total = len(alike)
        self.assertEqual([labels[r.result_id] for r in alike],
                         [f"Alpha Asset Management / Long-Dated Bonds / Overweight ({n} of {total})" for n in range(1, total + 1)])

    def test_every_view_has_a_word(self):
        self.assertEqual(set(rc.VIEW_WORDS), set(get_args(rc.View)))

    def test_document_label(self):
        document = self.file.documents[0]
        self.assertEqual(rc.document_label(document), f"{document.firm} / {document.title}")

    def test_labels_are_not_stored_in_the_file(self):
        text = rc.dumps(self.file)
        self.assertNotIn(self.labels[self.file.results[0].result_id], text)
        self.assertEqual(rc.results_problems(self.file), [])

    def test_stored_ids_are_whole(self):
        pattern = re.compile(r"^(?:res|ver|bat)_[0-9a-f]{32}$")
        self.assertRegex(self.file.batch.batch_id, pattern)
        for result in self.file.results:
            self.assertRegex(result.result_id, pattern)
            self.assertRegex(result.result_version, pattern)


class RegistryTest(unittest.TestCase):
    def test_every_code_is_complete(self):
        severities, stages = get_args(rc.Severity), get_args(rc.Stage)
        kinds = get_args(rc.DecisionKind)
        for code, entry in rc.REVIEW_REASONS.items():
            self.assertEqual(code, entry.code)
            self.assertIn(entry.severity, severities)
            self.assertIn(entry.stage, stages)
            self.assertTrue(entry.trigger)
            self.assertTrue(entry.display)
            self.assertLessEqual(set(entry.decision_kinds), set(kinds))

    def test_page_check_reasons_stay_information_only(self):
        for code, entry in rc.REVIEW_REASONS.items():
            if entry.stage == "page_check":
                self.assertEqual(entry.severity, "info", code)

    def test_confidence_caps_never_flag(self):
        for code in ("basis_inferred", "basis_forecast_delta", "evidence_degraded", "checker_thin", "visual_unverified_by_text", "call_language_downgraded"):
            self.assertEqual(rc.REVIEW_REASONS[code].severity, "info")

    def test_only_a_low_score_is_strong(self):
        strong = [code for code, entry in rc.REVIEW_REASONS.items() if entry.severity == "strong_review"]
        self.assertEqual(strong, ["low_confidence"])

    def test_unresolved_reasons_are_registered_and_flag(self):
        for code in rc.UNRESOLVED_REASON_CODES:
            self.assertEqual(rc.REVIEW_REASONS[code].severity, "review")

    def test_call_review_rule_matches_the_pipeline_rule(self):
        taxonomy = load_taxonomy()
        candidate = schemas.CandidateCall(
            source_id="s", chunk_id="c", sub_asset_raw="x", sub_asset_class="Duration", taxonomy_match="exact", view="O",
            call_language="directional", evidence_kind="prose", evidence_spans=("Duration is attractive for the coming year.",),
            locator="p.1", reasoning="r",
        )
        snapshot = "Duration is attractive for the coming year. " * 40
        cases = [
            (candidate, schemas.CheckVerdict(0, "pass", "pass", "pass", "decisive")),
            (replace(candidate, conflict=True), schemas.CheckVerdict(0, "pass", "pass", "pass", "decisive")),
            (replace(candidate, view="UNCERTAIN"), schemas.CheckVerdict(0, "pass", "pass", "pass", "decisive")),
            (candidate, schemas.CheckVerdict(0, "unclear", "pass", "pass", "adequate")),
            (candidate, None),
        ]
        for item, verdict in cases:
            scored = confidence.score_candidate(item, taxonomy=taxonomy, snapshot_text=snapshot, verdict=verdict, checker_enabled=True)
            self.assertEqual(
                rc.derive_call_review_status(confidence=scored.confidence, conflict=item.conflict, view=item.view, checker_status=scored.checker_status),
                scored.review_flag,
            )
        self.assertEqual(rc.derive_call_review_status(confidence=49, conflict=True, view="O", checker_status="confirmed"), "strong_review")

    def test_review_flag_strength_matches_or_review_flags(self):
        def reasons(*codes):
            return [rc.ReviewReason(code, rc.REVIEW_REASONS[code].severity, rc.REVIEW_REASONS[code].stage, "result", None, None, "") for code in codes]

        for flags, codes in ((["review", "none"], ("checker_unclear", "page_added")), (["review", "strong_review"], ("checker_unclear", "low_confidence")), (["none"], ("uncertain_view", "page_added"))):
            self.assertEqual(rc.derive_review_status(reasons(*codes)), reconcile._or_review_flags(flags))


class SharedValueSetsTest(unittest.TestCase):
    def test_literals_match_the_pipeline(self):
        for literal, values in (
            (rc.View, schemas.VALID_VIEWS),
            (rc.TaxonomyMatch, schemas.VALID_TAXONOMY_MATCHES),
            (rc.CallLanguage, schemas.VALID_CALL_LANGUAGES),
            (rc.EvidenceKind, schemas.VALID_EVIDENCE_KINDS),
            (rc.Basis, schemas.VALID_BASIS),
            (rc.DeltaUnit, schemas.VALID_DELTA_UNITS),
            (rc.EvidenceStrength, schemas.VALID_EVIDENCE_STRENGTHS),
        ):
            self.assertEqual(set(get_args(literal)), set(values))

    def test_failure_codes_match_the_pipeline(self):
        self.assertEqual(rc.FAILURE_REASON_CODES, assemble.ALL_REASON_CODES)

    def test_page_outcomes_are_todays_plus_not_checked(self):
        self.assertEqual(set(get_args(rc.PageOutcome)), set(pagecheck.OUTCOMES) | {"not_checked"})

    def test_match_basis_is_the_agreed_set(self):
        self.assertEqual(set(get_args(rc.MatchBasis)), {"whole_page", "columns", "pdf_read", "unverified", "ambiguous", "not_found"})

    def test_origin_is_markdown_or_pdf_and_the_row_adds_both(self):
        self.assertEqual(set(get_args(rc.EvidenceOrigin)), {"markdown", "pdf"})
        self.assertEqual(set(get_args(rc.RowEvidenceOrigin)), {"markdown", "pdf", "both"})

    def test_cap_constant_is_shared_by_every_cap(self):
        for value in (confidence.INFERRED_CAP, confidence.FORECAST_DELTA_CAP, confidence.CHECKER_THIN_CAP, confidence.DEGRADED_PROSE_CAP):
            self.assertEqual(value, confidence.CHECKER_UNCONFIRMED_CAP)


class ReviewFindingsTest(unittest.TestCase):
    """One case per finding from the independent review, so each stays fixed."""

    def setUp(self):
        self.file = synthetic_results()

    def _problems(self, file):
        return rc.results_problems(refreshed(file))

    def _assert_problem(self, file, fragment):
        problems = self._problems(file)
        self.assertTrue(any(fragment in item for item in problems), f"{fragment!r} not in {problems[:6]}")

    def _call(self, role_kind):
        decision = next(d for d in self.file.decisions if d.kind == role_kind)
        return decision

    # B1: review status is tied to calls and decisions.
    def test_every_required_reason_cannot_be_dropped(self):
        for code in (
            "low_confidence", "within_source_conflict", "uncertain_view", "checker_unclear", "checker_missing",
            "arbiter_resolved", "implied_challenge", "sibling_opposite_views", "shared_evidence_unranked",
            "shared_evidence_kept_separate", "shared_evidence_most_compelling", "precedence_resolved",
            "distinct_same_view_merged", "near_leaf_merged",
            "near_leaf_superseded", "near_leaf_needs_human", "checker_thin", "basis_inferred", "basis_forecast_delta",
            "evidence_degraded", "visual_unverified_by_text", "call_language_downgraded", "page_corrected", "page_added",
            "page_removed_ambiguous", "page_removed_not_found", "page_not_verified",
        ):
            with self.subTest(code=code):
                holder = next(r for r in self.file.results if any(x.code == code for x in r.review_reasons))
                reasons = tuple(x for x in holder.review_reasons if x.code != code)
                changed = replace(self.file, results=_replace_where(
                    self.file.results, lambda r: r is holder, review_reasons=reasons, review_status=rc.derive_review_status(reasons),
                ))
                removed = next(x for x in holder.review_reasons if x.code == code)
                if removed.decision_id:
                    decision = next(d for d in self.file.decisions if d.decision_id == removed.decision_id)
                    expected = f"decision {decision.kind} needs its review reason"
                else:
                    expected = f"a contributing call needs its {code} reason"
                self._assert_problem(changed, expected)

    def test_a_low_score_cannot_be_silently_unflagged(self):
        holder = next(r for r in self.file.results if r.review_status == "strong_review")
        changed = replace(self.file, results=_replace_where(self.file.results, lambda r: r is holder, review_reasons=(), review_status="none"))
        self._assert_problem(changed, "needs its low_confidence reason")

    def test_a_retained_calls_reason_must_bind_to_its_passage(self):
        holder = next(r for r in self.file.results if any(x.code == "checker_unclear" and x.scope == "passage" for x in r.review_reasons))
        reasons = tuple(replace(x, scope="result", passage_id=None) if x.code == "checker_unclear" else x for x in holder.review_reasons)
        changed = replace(self.file, results=_replace_where(self.file.results, lambda r: r is holder, review_reasons=reasons))
        self._assert_problem(changed, "needs its checker_unclear reason")

    def test_a_fact_reason_cannot_contradict_its_call(self):
        plain = self.file.results[0]
        for code in ("page_corrected", "basis_inferred", "low_confidence", "evidence_degraded", "checker_thin"):
            entry = rc.REVIEW_REASONS[code]
            reason = rc.ReviewReason(code, entry.severity, entry.stage, "result", None, None, "")
            changed = replace(self.file, results=_replace_where(
                self.file.results, lambda r: r is plain, review_reasons=(reason,), review_status=rc.derive_review_status((reason,)),
            ))
            with self.subTest(code=code):
                self._assert_problem(changed, f"reason {code} does not match")

    # B2: a PDF-read call that lost before the page check.
    def test_pdf_read_call_that_lost_before_page_check_is_representable(self):
        passage = next(p for p in self.file.passages if p.evidence_origin == "pdf" and p.page_outcome == "not_checked")
        self.assertEqual(passage.match_basis, "unverified")
        self.assertEqual(passage.locator.pages, passage.locator.cited_pages)
        self.assertEqual(rc.results_problems(self.file), [])

    # S1: a loser's own history is not the winner's.
    def test_a_superseded_rows_retained_duplicate_stays_out_of_the_winners_lineage(self):
        holder = next(r for r in self.file.results if len(r.lineage.displaced_call_ids) == 2)
        duplicates = next(
            d for d in self.file.decisions
            if d.kind == "assembly_same_view" and set(d.members[1].call_ids) <= set(holder.lineage.displaced_call_ids)
        )
        self.assertNotIn(duplicates.decision_id, holder.lineage.decision_ids)
        self.assertEqual(rc.results_problems(self.file), [])
        lineage = replace(holder.lineage, decision_ids=(*holder.lineage.decision_ids, duplicates.decision_id))
        self._assert_problem(replace(self.file, results=_replace_where(self.file.results, lambda r: r is holder, lineage=lineage)), "must contribute")

    # S2: an analyst group may hold firm spellings the join key does not fold.
    def test_grouped_sources_with_different_firm_spellings_pass(self):
        holder = next(r for r in self.file.results if r.firm == "Delta Group")
        documents = {d.document_version_id: d for d in self.file.documents}
        passages = {p.passage_id: p for p in self.file.passages}
        firms = {documents[passages[item].document_version_id].firm_key for item in holder.passage_ids}
        self.assertEqual(len(firms), 2)
        self.assertEqual(rc.results_problems(self.file), [])

    def test_ungrouped_passage_from_another_firm_is_rejected(self):
        holder = next(r for r in self.file.results if r.firm == "Delta Group")
        changed = replace(self.file, documents=_replace_where(self.file.documents, lambda d: d.group_id is not None, group_id=None))
        self.assertTrue(holder)
        self._assert_problem(changed, "another firm")

    def test_a_group_does_not_excuse_an_unrelated_firm(self):
        # The group must hold the row's own firm: any group_id on the document is not enough.
        holder = next(r for r in self.file.results if r.firm == "Delta Group")
        changed = replace(self.file, results=_replace_where(self.file.results, lambda r: r is holder, firm="Unrelated Firm", firm_key="unrelated firm"))
        self._assert_problem(changed, "another firm")

    # S3: the writer's check is the reader's check.
    def test_a_file_that_validates_also_loads(self):
        candidate = self.file.candidates[0]
        changed = replace(self.file, candidates=_replace_where(self.file.candidates, lambda c: c is candidate, cited_pages=(0,)))
        with self.assertRaises(rc.ResultsValidationError):
            rc.validate_results(changed)
        self.assertEqual(rc.load_results(rc.dumps(self.file)), self.file)

    def test_page_zero_is_not_a_page_at_intake(self):
        self.assertEqual(pagecheck.cited_pages("p.0 - Rankings table"), (0,))
        self._assert_problem(
            replace(self.file, candidates=_replace_where(self.file.candidates, lambda c: c is self.file.candidates[0], cited_pages=(0,))),
            "outside the allowed range",
        )

    # S4: inconsistent records that used to pass.
    def test_a_hard_failed_candidate_cannot_have_a_call(self):
        call = self.file.validated_calls[0]
        failure = next(f for f in self.file.failures if f.reason_code == "quote_not_found")
        changed = replace(self.file, failures=_replace_where(self.file.failures, lambda f: f is failure, candidate_id=call.candidate_id))
        self._assert_problem(changed, "a hard validation failure has no validated call")

    def test_an_open_view_must_stay_represented(self):
        decision = next(d for d in self.file.decisions if d.kind == "reconcile_near_leaf_needs_human")
        gone = decision.members[0].primary_call_id
        results = tuple(r for r in self.file.results if gone not in r.lineage.contributing_call_ids)
        results = tuple(replace(r, output_ordinal=index) for index, r in enumerate(results))
        self._assert_problem(replace(self.file, results=results), "an open view must stay represented")

    def test_a_member_that_lost_cannot_contribute(self):
        decision = next(d for d in self.file.decisions if d.kind == "assembly_cross_leaf")
        dropped = next(m for m in decision.members if m.role == "dropped")
        holder = next(r for r in self.file.results if decision.decision_id in r.lineage.decision_ids)
        call = next(c for c in self.file.validated_calls if c.call_id == dropped.primary_call_id)
        lineage = replace(holder.lineage, contributing_call_ids=(*holder.lineage.contributing_call_ids, call.call_id))
        changed = replace(self.file, results=_replace_where(self.file.results, lambda r: r is holder, lineage=lineage, passage_ids=(*holder.passage_ids, call.passage_id)))
        self._assert_problem(changed, "a member that lost cannot contribute")

    def test_failure_stage_is_binding(self):
        failure = next(f for f in self.file.failures if f.reason_code == "merged_by_reconcile")
        self._assert_problem(replace(self.file, failures=_replace_where(self.file.failures, lambda f: f is failure, stage="ingest")), "stage does not fit")

    def test_evidence_retained_is_binding_both_ways(self):
        failure = next(f for f in self.file.failures if f.reason_code == "merged_by_reconcile")
        changed = replace(self.file, failures=_replace_where(self.file.failures, lambda f: f is failure, evidence_retained=False, related_result_id=None))
        problems = self._problems(changed)
        self.assertTrue(any("evidence retained must say" in item for item in problems))
        self.assertTrue(any("names the result it fed" in item for item in problems))
        self.assertTrue(any("keeps its evidence" in item for item in problems))

    def test_member_facts_must_be_its_primary_calls(self):
        decision = next(d for d in self.file.decisions if d.kind == "reconcile_exact_merge")
        for field, value in (("sub_asset_class", "Invented Leaf"), ("basis", "inferred"), ("view", "U")):
            members = (replace(decision.members[0], **{field: value}), decision.members[1])
            changed = replace(self.file, decisions=_replace_where(self.file.decisions, lambda d: d is decision, members=members))
            self._assert_problem(changed, "member leaf, view or basis")

    def test_rule_and_verdict_must_fit_the_kind(self):
        merge = next(d for d in self.file.decisions if d.kind == "reconcile_exact_merge")
        self._assert_problem(replace(self.file, decisions=_replace_where(self.file.decisions, lambda d: d is merge, rule="recency")), "rule does not fit")
        same = next(d for d in self.file.decisions if d.kind == "assembly_same_view")
        self._assert_problem(replace(self.file, decisions=_replace_where(self.file.decisions, lambda d: d is same, rule="same_view_merge")), "rule does not fit")
        self._assert_problem(replace(self.file, decisions=_replace_where(self.file.decisions, lambda d: d is merge, verdict="distinct")), "verdict does not fit")
        historical = synthetic_results(historical=True)
        distinct_open = next(d for d in historical.decisions if d.kind == "reconcile_exact_unresolved" and d.verdict == "distinct_claims")
        self._assert_problem(replace(historical, decisions=_replace_where(historical.decisions, lambda d: d is distinct_open, rule="needs_human")), "rule needs_human unless")

    def test_a_canonical_near_leaf_must_belong_to_its_merge_group(self):
        merge = next(d for d in self.file.decisions if d.kind == "reconcile_near_leaf_merge")
        changed = replace(self.file, decisions=_replace_where(self.file.decisions, lambda d: d is merge,
                                                               canonical_leaf="Gold/Precious"))
        self._assert_problem(changed, "canonical leaf must belong to a merge member")

    def test_precedence_needs_a_loser(self):
        decision = next(d for d in self.file.decisions if d.kind == "reconcile_exact_precedence")
        changed = replace(self.file, decisions=_replace_where(self.file.decisions, lambda d: d is decision, members=decision.members[:1]))
        self._assert_problem(changed, "at least one other member")

    def test_canonical_leaf_must_be_locked(self):
        decision = next(d for d in self.file.decisions if d.kind == "reconcile_near_leaf_merge")
        changed = replace(self.file, decisions=_replace_where(self.file.decisions, lambda d: d is decision, canonical_leaf="Invented Leaf"))
        self._assert_problem(changed, "canonical leaf is not a locked")

    def test_canonical_leaf_only_on_a_near_leaf_merge(self):
        decision = next(d for d in self.file.decisions if d.kind == "reconcile_exact_merge")
        changed = replace(self.file, decisions=_replace_where(self.file.decisions, lambda d: d is decision, canonical_leaf="Duration"))
        self._assert_problem(changed, "only a near-leaf merge")

    def test_a_supersede_needs_conflicting_views(self):
        for kind in ("reconcile_exact_precedence", "reconcile_near_leaf_supersede"):
            decision = next(d for d in self.file.decisions if d.kind == kind)
            members = tuple(replace(m, view=decision.members[0].view) for m in decision.members)
            changed = replace(self.file, decisions=_replace_where(self.file.decisions, lambda d: d is decision, members=members))
            with self.subTest(kind=kind):
                self._assert_problem(changed, "a supersede needs conflicting views")

    def test_a_same_view_winner_has_the_highest_score(self):
        decision = next(d for d in self.file.decisions if d.kind == "reconcile_exact_merge" and d.members[0].confidence > d.members[1].confidence)
        members = (replace(decision.members[0], role="merged"), replace(decision.members[1], role="winner"))
        changed = replace(self.file, decisions=_replace_where(self.file.decisions, lambda d: d is decision, members=members))
        self._assert_problem(changed, "a same-view winner has the highest score")

    def test_stated_over_implied_shape(self):
        decision = next(d for d in self.file.decisions if d.kind == "assembly_stated_over_implied")
        swapped = tuple(replace(m, basis="inferred" if m.role == "winner" else "stated") for m in decision.members)
        changed = replace(self.file, decisions=_replace_where(self.file.decisions, lambda d: d is decision, members=swapped))
        self._assert_problem(changed, "the winner must be a stated call")
        self._assert_problem(changed, "a challenge is an inferred call")
        no_challenge = tuple(m for m in decision.members if m.role != "challenger")
        changed = replace(self.file, decisions=_replace_where(self.file.decisions, lambda d: d is decision, members=no_challenge))
        self._assert_problem(changed, "a challenge is an inferred call")

    def test_an_open_exact_view_cannot_be_merely_displaced(self):
        historical = synthetic_results(historical=True)
        decision = next(d for d in historical.decisions if d.kind == "reconcile_exact_unresolved")
        gone = decision.members[0].primary_call_id
        kept = next(r for r in historical.results if gone not in r.lineage.contributing_call_ids)
        lineage = replace(kept.lineage, displaced_call_ids=(*kept.lineage.displaced_call_ids, gone))
        results = tuple(replace(r, lineage=lineage) if r is kept else r for r in historical.results if gone not in r.lineage.contributing_call_ids)
        results = tuple(replace(r, output_ordinal=index) for index, r in enumerate(results))
        self._assert_problem(replace(historical, results=results), "an open view must stay represented")

    def test_a_shared_evidence_open_view_may_lose_later(self):
        # The gate failed closed and kept both rows; the exact pass then superseded one.
        build = SyntheticBuilder()
        alpha = build.document("alpha", "Alpha AM")
        kept = build.call(alpha, "Duration", "O", "Duration and bonds should both do well.")
        lost = build.call(alpha, "Long-Dated Bonds", "O", "Duration and bonds should both do well.", confidence=70)
        other = build.call(alpha, "Long-Dated Bonds", "U", "Long bonds will struggle in the coming year.", confidence=85)
        gate = build.decision("shared_evidence", "assembly_shared_evidence_failed", [build.member(kept, "kept_unresolved"), build.member(lost, "kept_unresolved")])
        precedence = build.decision("exact_scope", "reconcile_exact_precedence", [build.member(other, "winner"), build.member(lost, "superseded")], verdict="same_claim", rule="confidence")
        result = build.result("Alpha AM", "Duration", "O", [kept], decisions=(gate,), unresolved=(gate,), reasons=(build.reason("shared_evidence_unranked", decision=gate),))
        winner = build.result("Alpha AM", "Long-Dated Bonds", "U", [other], displaced=(lost,), decisions=(precedence,), reasons=(build.reason("precedence_resolved", decision=precedence),))
        build.failure("superseded_by_reconcile", document=alpha, call=lost, related=winner, decision=precedence)
        self.assertTrue(result)
        self.assertEqual(rc.results_problems(build.finish()), [])

    def test_a_confirmed_checker_keeps_its_strength(self):
        passage = next(p for p in self.file.passages if p.checker.status == "confirmed" and p.checker.evidence_strength == "thin")
        changed = replace(passage, checker=replace(passage.checker, evidence_strength=None))
        self.assertTrue(rc.checker_problems(changed))

    def test_merged_rows_reason_moves_to_passage_scope(self):
        # A merge's union is not literal: a loser's own fact binds to its passage.
        build = SyntheticBuilder()
        alpha = build.document("alpha", "Alpha AM")
        beta = build.document("beta", "Alpha AM")
        winner = build.call(alpha, "Duration", "O", "Duration is attractive here.", confidence=90)
        loser = build.call(beta, "Duration", "O", "We also like duration here.", confidence=80, conflict=True)
        merge = build.decision("exact_scope", "reconcile_exact_merge", [build.member(winner, "winner"), build.member(loser, "merged")], verdict="same_claim", rule="same_view_merge")
        result = build.result("Alpha AM", "Duration", "O", [winner, loser], decisions=(merge,))
        build.failure("merged_by_reconcile", document=beta, call=loser, related=result, decision=merge)
        file = build.finish()
        self.assertEqual(rc.results_problems(file), [])
        bound = next(x for x in file.results[0].review_reasons if x.code == "within_source_conflict")
        self.assertEqual((bound.scope, bound.passage_id), ("passage", loser.passage_id))
        moved = tuple(replace(x, scope="result", passage_id=None) for x in file.results[0].review_reasons)
        self.assertTrue(rc.results_problems(refreshed(replace(file, results=(replace(file.results[0], review_reasons=moved),)))))

    def test_primary_must_be_the_final_merges_winner(self):
        holder = next(r for r in self.file.results if any(
            d.kind == "reconcile_exact_merge" and d.decision_id in r.lineage.decision_ids for d in self.file.decisions))
        first, second = holder.lineage.contributing_call_ids
        lineage = replace(holder.lineage, primary_call_id=second, contributing_call_ids=(second, first))
        changed = replace(self.file, results=_replace_where(self.file.results, lambda r: r is holder, lineage=lineage, passage_ids=tuple(reversed(holder.passage_ids))))
        self._assert_problem(changed, "final merge's winner")

    def test_score_caps_must_follow_their_causes(self):
        degraded = next(c for c in self.file.validated_calls if c.evidence_degraded)
        self._assert_problem(replace(self.file, validated_calls=_replace_where(self.file.validated_calls, lambda c: c is degraded, score_caps=())), "score caps do not follow")
        plain = next(c for c in self.file.validated_calls if not c.score_caps)
        self._assert_problem(replace(self.file, validated_calls=_replace_where(self.file.validated_calls, lambda c: c is plain, score_caps=("inferred",))), "score caps do not follow")

    def test_relaxed_quote_tier_must_be_degraded(self):
        degraded = next(c for c in self.file.validated_calls if c.evidence_degraded)
        self._assert_problem(replace(self.file, validated_calls=_replace_where(self.file.validated_calls, lambda c: c is degraded, evidence_degraded=False, score_caps=())), "must be marked degraded")

    def test_effective_language_must_follow_the_candidate(self):
        call = next(c for c in self.file.validated_calls if c.effective_call_language == "explicit_stance")
        self._assert_problem(replace(self.file, validated_calls=_replace_where(self.file.validated_calls, lambda c: c is call, effective_call_language="implied")), "effective call language")

    def test_validated_call_needs_a_taxonomy_match(self):
        call = self.file.validated_calls[0]
        changed = replace(self.file, candidates=_replace_where(self.file.candidates, lambda c: c.candidate_id == call.candidate_id, taxonomy_match="none"))
        self._assert_problem(changed, "needs a locked taxonomy leaf")

    def test_impossible_date_rejected(self):
        payload = json.loads(rc.dumps(self.file))
        payload["documents"][0]["date_iso"] = "2026-13-45"
        with self.assertRaises(rc.ResultsValidationError):
            rc.decode(rc.ResultsFile, payload)

    # S5: the locked taxonomy is the default.
    def test_invented_leaf_rejected_with_no_taxonomy_argument(self):
        result = self.file.results[0]
        changed = refreshed(replace(self.file, results=_replace_where(self.file.results, lambda r: r is result, sub_asset_class="Invented Leaf")))
        with self.assertRaises(rc.ResultsValidationError):
            rc.load_results(rc.dumps(changed))

    # S6, S7: a code commit, a label or an overlay pointer does not move a version.
    def test_processing_change_moves_no_version(self):
        reference = self.file.processing[0]
        moved = replace(reference, code_commit="another-commit")
        moved = replace(moved, processing_id=rc.processing_id(
            moved.stage, moved.code_commit, moved.working_tree_clean, moved.implementation_sha256,
            moved.taxonomy_sha256, moved.prompt_sha256, moved.model_settings))
        changed = replace(
            self.file, processing=(moved,),
            candidates=tuple(replace(c, processing_id=moved.processing_id) for c in self.file.candidates),
            validated_calls=tuple(replace(c, processing_id=moved.processing_id) for c in self.file.validated_calls),
            decisions=tuple(replace(d, processing_id=moved.processing_id) for d in self.file.decisions),
            results=tuple(replace(r, lineage=replace(r.lineage, processing_ids=(moved.processing_id,))) for r in self.file.results),
        )
        rebuilt = refreshed(changed)
        self.assertEqual(rebuilt.content_sha256, self.file.content_sha256)
        self.assertEqual([r.result_version for r in rebuilt.results], [r.result_version for r in self.file.results])
        self.assertEqual(rc.results_problems(rebuilt), [])

    def test_run_label_moves_the_batch_but_not_the_content(self):
        documents = [d.document_version_id for d in self.file.documents]
        changed = replace(self.file, batch=rc.Batch(rc.batch_id("another-run", documents), "another-run", self.file.batch.generated_at))
        self.assertEqual(rc.content_sha256(changed), self.file.content_sha256)
        self.assertEqual(rc.results_problems(changed), [])

    def test_overlay_pointer_moves_no_hash_so_a_written_file_cannot_hold_one(self):
        result = self.file.results[0]
        changed = replace(self.file, results=_replace_where(
            self.file.results, lambda r: r is result, decision_ref=rc.DecisionRef("decisions.jsonl", "overlay-1"),
        ))
        self.assertEqual(rc.content_sha256(changed), self.file.content_sha256)
        self.assertTrue(any("decision_ref" in item for item in rc.results_problems(changed)))

    # S9: this legacy synthetic file covers all pre-experiment shapes.
    def test_synthetic_file_holds_every_shape(self):
        historical = synthetic_results(historical=True)
        # Conflict-rule and text decisions come from reconciliation itself; see
        # tests/unit/test_result_producer.py.
        self.assertEqual({d.kind for d in historical.decisions}, set(get_args(rc.DecisionKind)) - {"reconcile_exact_distinct"}
                         - rc.VIEW_DECISION_KINDS)
        self.assertEqual({x.code for r in historical.results for x in r.review_reasons},
                         set(rc.REVIEW_REASONS) - {"qualifier_attachment_ambiguous", "text_conflict_resolved",
                                                   "text_conflict_unresolved", "conflict_rule_resolved",
                                                   "conflict_rule_uncertain"})
        self.assertEqual({f.reason_code for f in self.file.failures},
                         rc.FAILURE_REASON_CODES - {"qualifier_quote_not_found", "qualifier_unattached", "conflicting_views_consolidated"})
        self.assertEqual({c.chunk.kind for c in self.file.candidates}, set(get_args(rc.ChunkKind)))

    def test_failure_stage_table_covers_every_code(self):
        self.assertEqual(set(rc.FAILURE_STAGES), rc.FAILURE_REASON_CODES)

    # S10: the visual-locator gate keeps today's test, with a safe page read.
    def test_table_evidence_needs_a_specific_locator(self):
        call = next(c for c in self.file.validated_calls if c.visual_unverified_by_text)
        changed = replace(self.file, candidates=_replace_where(self.file.candidates, lambda c: c.candidate_id == call.candidate_id, region_specific=False))
        self._assert_problem(changed, "needs a specific locator")

    def test_a_locator_with_no_page_fails_the_table_gate(self):
        candidate = next(c for c in self.file.candidates if c.locator_text == "S&P 500 table" and c.evidence_kind == "table")
        self.assertFalse(candidate.region_specific)
        self.assertEqual(candidate.cited_pages, ())
        failure = next(f for f in self.file.failures if f.candidate_id == candidate.candidate_id)
        self.assertEqual(failure.reason_code, "visual_locator_missing")

    # Minor: text that cannot be encoded fails validation rather than crashing.
    def test_lone_surrogate_is_rejected_cleanly(self):
        payload = rc.dumps(self.file).replace('"synthetic"', '"\\ud800"', 1)
        with self.assertRaises(rc.ResultsValidationError):
            rc.parse_results(payload)

    # Minor: the verifier leaves a record on the candidate, pass or fail.
    def test_visual_verifier_record_is_kept(self):
        candidate = next(c for c in self.file.candidates if c.visual_verifier_record is not None)
        failure = next(f for f in self.file.failures if f.candidate_id == candidate.candidate_id)
        self.assertEqual(failure.reason_code, "quote_not_found_visual")


class SchemaFileTest(unittest.TestCase):
    def setUp(self):
        self.schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        self.payload = json.loads(rc.dumps(synthetic_results()))

    def test_committed_schema_is_generated_from_the_model(self):
        self.assertEqual(self.schema, rc.results_json_schema())

    def test_every_dataclass_has_a_closed_definition(self):
        optional_fields = {
            "Candidate": {"scope", "horizon", "qualifiers"},
            "ProcessingRef": {"text_layout"},
            "ValidatedCall": {"review_policy"},
            "ValidatedQualifier": {"physical_page", "char_span", "target_candidate_id", "verification_status",
                                   "attachment_status", "candidate_cited_pages"},
            "AuthoritativeResult": {"scope", "horizon", "qualifiers"},
            "Failure": {"qualifiers", "rejected_qualifier"},
            "ResultsFile": {"validated_qualifiers"},
        }
        for name, definition in self.schema["$defs"].items():
            self.assertIs(definition["additionalProperties"], False, name)
            optional = optional_fields.get(name, set())
            self.assertEqual(sorted(set(definition["properties"]) - optional), definition["required"], name)

    def test_a_valid_file_passes_the_schema(self):
        self.assertEqual(json_schema_errors(self.schema, self.payload), [])

    def test_processing_layout_stage_matches_decoder_and_schema(self):
        base = self.payload["processing"][0]
        for stage in get_args(rc.Stage):
            for layout in ("absent", None, "fixed_width", "paragraph", "whole_document"):
                with self.subTest(stage=stage, layout=layout):
                    ref = {**base, "stage": stage}
                    if layout != "absent":
                        ref["text_layout"] = layout
                    expected = stage == "extraction" or layout in (None, "absent")
                    payload = {**self.payload, "processing": [ref]}
                    self.assertEqual(not json_schema_errors(self.schema, payload), expected)
                    if expected:
                        rc.decode(rc.ProcessingRef, ref)
                    else:
                        with self.assertRaisesRegex(rc.ResultsValidationError, "only extraction"):
                            rc.decode(rc.ProcessingRef, ref)

    def test_schema_rejects_what_the_decoder_rejects(self):
        cases = []
        extra = json.loads(json.dumps(self.payload)); extra["results"][0]["agent_verdict"] = "x"; cases.append(extra)
        missing = json.loads(json.dumps(self.payload)); del missing["results"][0]["view"]; cases.append(missing)
        enum = json.loads(json.dumps(self.payload)); enum["passages"][0]["match_basis"] = "guessed"; cases.append(enum)
        pattern = json.loads(json.dumps(self.payload)); pattern["results"][0]["result_id"] = "res_1"; cases.append(pattern)
        score = json.loads(json.dumps(self.payload)); score["results"][0]["confidence"] = 101; cases.append(score)
        integer_id = json.loads(json.dumps(self.payload)); integer_id["results"][0]["lineage"]["primary_call_id"] = 12345; cases.append(integer_id)
        boolean = json.loads(json.dumps(self.payload)); boolean["results"][0]["confidence"] = True; cases.append(boolean)
        for case in cases:
            self.assertTrue(json_schema_errors(self.schema, case))

    def test_calendar_dates_agree_with_decoder(self):
        for date, valid in (("0001-01-01", True), ("9999-12-31", True),
                            ("2000-02-29", True), ("2024-02-29", True),
                            ("1900-02-29", False), ("2100-02-29", False),
                            ("2023-02-29", False), ("2024-04-31", False),
                            ("2024-02-30", False), ("0000-01-01", False),
                            ("2024-00-01", False), ("2024-01-00", False),
                            ("2024-01-01\n", False)):
            with self.subTest(date=date):
                payload = json.loads(json.dumps(self.payload))
                payload["documents"][0]["date_iso"] = date
                self.assertEqual(not json_schema_errors(self.schema, payload), valid)
                if valid:
                    rc.parse_results(json.dumps(payload))
                else:
                    with self.assertRaises(rc.ResultsValidationError):
                        rc.parse_results(json.dumps(payload))

    def test_decision_reference_requires_full_id(self):
        for identifier, valid in (("dec_" + "a" * 32, True), ("overlay-1", False),
                                  ("dec_" + "a" * 31, False), ("dec_" + "A" * 32, False)):
            with self.subTest(identifier=identifier):
                ref = {"decisions_file": "decisions.jsonl", "decision_id": identifier}
                payload = json.loads(json.dumps(self.payload))
                payload["results"][0]["decision_ref"] = ref
                self.assertEqual(not json_schema_errors(self.schema, payload), valid)
                if valid:
                    rc.decode(rc.DecisionRef, ref)
                else:
                    with self.assertRaises(rc.ResultsValidationError):
                        rc.decode(rc.DecisionRef, ref)

    def test_calendar_timestamps_agree_with_decoder(self):
        for timestamp, valid in (("0001-01-01T00:00:00Z", True),
                                 ("9999-12-31T23:59:59Z", True),
                                 ("2000-02-29T12:34:56Z", True),
                                 ("1900-02-29T12:34:56Z", False),
                                 ("2026-02-30T12:34:56Z", False),
                                 ("2026-01-01T24:00:00Z", False),
                                 ("2026-01-01T23:60:00Z", False),
                                 ("2026-01-01T23:59:60Z", False),
                                 ("2026-01-01T00:00:00Z\n", False)):
            with self.subTest(timestamp=timestamp):
                payload = json.loads(json.dumps(self.payload))
                payload["batch"]["generated_at"] = timestamp
                self.assertEqual(not json_schema_errors(self.schema, payload), valid)
                if valid:
                    rc.parse_results(json.dumps(payload))
                else:
                    with self.assertRaises(rc.ResultsValidationError):
                        rc.parse_results(json.dumps(payload))

    def test_schema_integer_and_strict_decoder_have_distinct_rules(self):
        self.payload["results"][0]["confidence"] = 90.0
        self.assertEqual(json_schema_errors(self.schema, self.payload), [])
        with self.assertRaisesRegex(rc.ResultsValidationError, "must be an integer"):
            rc.decode(rc.ResultsFile, self.payload)
        for value in (90.5, float("inf"), float("nan"), True):
            with self.subTest(value=value):
                self.assertTrue(json_schema_errors({"type": "integer"}, value))

    def test_schema_and_decoder_reject_final_newline_in_identifier(self):
        self.payload["results"][0]["result_id"] += "\n"
        self.assertTrue(json_schema_errors(self.schema, self.payload))
        with self.assertRaisesRegex(rc.ResultsValidationError, "does not match the required format"):
            rc.decode(rc.ResultsFile, self.payload)

    def test_unanchored_schema_pattern_is_not_silently_misinterpreted(self):
        with self.assertRaisesRegex(ValueError, "only anchored"):
            json_schema_errors({"type": "string", "pattern": "foo"}, "foo")

    def test_schema_ships_with_the_package(self):
        self.assertIn('"results_schema.json"', (REPO / "pyproject.toml").read_text(encoding="utf-8"))

    def test_no_legacy_or_action_field(self):
        text = SCHEMA_PATH.read_text(encoding="utf-8")
        for name in ("agent_verdict", "crosscheck", "action", "effective"):
            self.assertNotIn(f'"{name}"', text)

    def test_decision_reference_defines_no_action_set(self):
        self.assertEqual({item.name for item in fields(rc.DecisionRef)}, {"decisions_file", "decision_id"})
        self.assertTrue(all(result.decision_ref is None for result in synthetic_results().results))


class SpecificationSyncTest(unittest.TestCase):
    """The prose specification must name everything the model and pipeline define."""

    def setUp(self):
        self.doc = DOC_PATH.read_text(encoding="utf-8")

    def _records(self):
        found, queue = [], [rc.ResultsFile]
        while queue:
            record = queue.pop()
            if record in found:
                continue
            found.append(record)
            for item in fields(record):
                hint = rc._hints(record)[item.name]
                stack = [hint]
                while stack:
                    current = stack.pop()
                    if isinstance(current, type) and is_dataclass(current):
                        queue.append(current)
                    stack.extend(get_args(current))
        return found

    def test_every_field_is_specified(self):
        for record in self._records():
            for item in fields(record):
                self.assertIn(f"`{item.name}`", self.doc, f"{record.__name__}.{item.name}")

    def test_every_reason_code_is_specified(self):
        for code, entry in rc.REVIEW_REASONS.items():
            self.assertIn(f"| `{code}` | {entry.severity} | {entry.stage} | {entry.trigger} |", self.doc)

    def test_every_failure_code_is_specified(self):
        for code in rc.FAILURE_REASON_CODES:
            self.assertIn(f"`{code}`", self.doc)

    def test_every_decision_kind_is_specified(self):
        for kind in get_args(rc.DecisionKind):
            self.assertIn(f"`{kind}`", self.doc)

    def test_every_current_column_is_projected(self):
        for columns in (
            assemble.OUTPUT_COLUMNS, assemble.FAILURE_COLUMNS, assemble.CLIENT_FAILURE_COLUMNS, export.CLIENT_COLUMNS,
            pagecheck.AUDIT_COLUMNS, reconcile.AUDIT_COLUMNS, reconcile.NEARLEAF_AUDIT_COLUMNS, reconcile.COVERAGE_COLUMNS,
            sharedevidence.AUDIT_COLUMNS,
        ):
            for column in columns:
                self.assertIn(f"`{column}`", self.doc, column)

    def test_no_private_paths_or_client_names_in_the_specification(self):
        self.assertNotIn("/Users/", self.doc)
        self.assertNotIn("client-inputs", self.doc)


if __name__ == "__main__":
    unittest.main()
