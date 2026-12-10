"""Incomplete stage responses are repaired; once repairs run out the stage's
existing failed-call outcome applies. Synthetic inputs and fake runners only."""
import json
from dataclasses import replace
import subprocess
from types import SimpleNamespace

import pytest

from marketsrecon import cli_transport, llm, reconcile, run, sharedevidence
from marketsrecon.recording import RecordingContext
from marketsrecon.schemas import CandidateCall
from marketsrecon.taxonomy import load_taxonomy
from tests.unit.test_reconcile import _nl_row
from tests.unit.test_run import _echoed_candidate, _md_source, _passing_verdicts


QUOTE = "We are overweight US Equities over the coming year."
KWARGS = dict(engine="claude", model="fable", effort="high")


def _context(tmp_path, stage):
    return RecordingContext("completeness", tmp_path / "records", stage)


def _runner(*responses):
    """Answer with each response in turn, repeating the last; keep the prompts."""
    prompts = []

    def runner(command, prompt):
        prompts.append(prompt)
        text = responses[min(len(prompts), len(responses)) - 1]
        return subprocess.CompletedProcess(command, 0, text, "")

    runner.prompts = prompts
    return runner


def _statuses(context):
    index = json.loads((context.record_dir / "index.json").read_text())
    return [json.loads((context.record_dir / item["file"]).read_text())["status"] for item in index["attempts"]]


# --------------------------------------------------------------------------- #
# Checker
# --------------------------------------------------------------------------- #


def _candidate():
    return CandidateCall.from_mapping(_echoed_candidate("s1", "char:0-2000", "US Equities", QUOTE, "char:0-2000"))


def _verdicts(*indexes):
    payload = json.loads(_passing_verdicts(1))["verdicts"][0]
    return json.dumps({"verdicts": [{**payload, "index": index} for index in indexes]})


def _check(tmp_path, runner, count=2):
    context = _context(tmp_path, "checker")
    result = run._check_candidates(_md_source("s1", "Synthetic", "Synthetic outlook"),
                                   [_candidate() for _ in range(count)], runner=runner, context=context, **KWARGS)
    return result, context


@pytest.mark.parametrize("incomplete, problem", [
    (_verdicts(0), "missing [1]"),
    (_verdicts(0, 1, 1), "repeated [1]"),
    (_verdicts(0, 1, 2), "not submitted [2]"),
])
def test_checker_repairs_an_incomplete_response(tmp_path, incomplete, problem):
    runner = _runner(incomplete, _verdicts(1, 0))
    (verdicts, failure), context = _check(tmp_path, runner)
    assert failure is None
    assert sorted(verdicts) == [0, 1]
    assert len(runner.prompts) == 2 and problem in runner.prompts[1]
    assert _statuses(context) == ["parse_error", "success"]


def test_checker_incomplete_after_repairs_is_the_failed_call(tmp_path):
    runner = _runner(_verdicts(0))
    (verdicts, failure), context = _check(tmp_path, runner)
    # The same outcome as any failed checker call: no verdicts, a checker_error
    # record, so every candidate reads "Checker: not run" at capped confidence.
    assert verdicts == {}
    assert failure.reason_code == "checker_error" and failure.chunk_id == "checker"
    assert len(runner.prompts) == 3
    assert _statuses(context) == ["parse_error"] * 3


def test_checker_complete_response_is_unchanged(tmp_path):
    raw = _verdicts(1, 0)
    (verdicts, failure), _ = _check(tmp_path, _runner(raw))
    assert failure is None
    expected = {verdict.index: verdict for verdict in llm.parse_verdicts(raw)}
    assert verdicts == expected


# --------------------------------------------------------------------------- #
# Arbiter
# --------------------------------------------------------------------------- #


def _arbitrate(tmp_path, runner):
    arbiter = run._make_arbiter("", runner=runner, context=_context(tmp_path, "arbiter"), **KWARGS)
    return arbiter([SimpleNamespace(candidate=_candidate()), SimpleNamespace(candidate=_candidate())])


@pytest.mark.parametrize("incomplete", [
    '{"reasoning": "no winner named"}',
    '{"winning_index": 2, "reasoning": "not a submitted candidate"}',
])
def test_arbiter_repairs_an_incomplete_response(tmp_path, incomplete):
    runner = _runner(incomplete, '{"winning_index": 1, "reasoning": "the dial is explicit"}')
    assert _arbitrate(tmp_path, runner) == (1, "the dial is explicit")
    assert len(runner.prompts) == 2


def test_arbiter_incomplete_after_repairs_leaves_the_conflict_unresolved(tmp_path):
    runner = _runner('{"reasoning": "no winner named"}')
    winner, reasoning = _arbitrate(tmp_path, runner)
    assert winner is None and reasoning.startswith("arbiter error: ")
    assert len(runner.prompts) == 3


@pytest.mark.parametrize("raw", [
    '{"winning_index": null, "reasoning": "two horizons"}',
    '{"winning_index": 0, "reasoning": "more specific"}',
])
def test_arbiter_complete_response_is_unchanged(tmp_path, raw):
    runner = _runner(raw)
    assert _arbitrate(tmp_path, runner) == llm.parse_arbitration(raw)
    assert len(runner.prompts) == 1


# --------------------------------------------------------------------------- #
# Shared-evidence gate
# --------------------------------------------------------------------------- #


def _groups():
    def member(row_id, leaf):
        return sharedevidence.Member(row_id, leaf, "O", "stance", "stated", "Equities", "Equities")

    return [
        sharedevidence.EvidenceGroup(0, "Synthetic", "Synthetic outlook", QUOTE,
                                     (member(0, "US Equities"), member(1, "Japan Equities")), "s1"),
        sharedevidence.EvidenceGroup(1, "Synthetic", "Synthetic outlook", QUOTE,
                                     (member(2, "UK Equities"), member(3, "Japan Equities")), "s1"),
    ]


def _select(*groups):
    return json.dumps({"groups": [{"group_id": g, "keep": keep, "reason": "direct"} for g, keep in groups]})


COMPLETE_SELECT = _select((0, [0]), (1, [2, 3]))


def _judge(tmp_path, runner):
    return sharedevidence.judge_groups(_groups(), runner=runner, context=_context(tmp_path, "shared_evidence"),
                                       **KWARGS)


@pytest.mark.parametrize("incomplete, problem", [
    (_select((0, [0])), "missing [1]"),
    (_select((0, [0]), (1, [2]), (5, [2])), "not submitted [5]"),
    (_select((0, [0, 2]), (1, [2])), "row_ids [2]"),
])
def test_shared_evidence_repairs_an_incomplete_response(tmp_path, incomplete, problem):
    runner = _runner(incomplete, COMPLETE_SELECT)
    verdicts = _judge(tmp_path, runner)
    assert {g: (v.keep, v.failed) for g, v in verdicts.items()} == {0: ((0,), False), 1: ((2, 3), False)}
    assert len(runner.prompts) == 2 and problem in runner.prompts[1]


def test_shared_evidence_incomplete_after_repairs_keeps_all_rows_for_review(tmp_path):
    runner = _runner(_select((0, [0])))
    verdicts = _judge(tmp_path, runner)
    assert len(runner.prompts) == 3
    assert all(v.failed and v.reason == sharedevidence._FAILED_REASON for v in verdicts.values())
    for group in _groups():
        outcome = sharedevidence.apply_verdict(group, verdicts[group.group_id])
        assert outcome.failed and outcome.review and outcome.dropped == ()
        assert outcome.kept == tuple(m.row_id for m in group.members)


def test_shared_evidence_complete_response_is_unchanged(tmp_path):
    runner = _runner(COMPLETE_SELECT)
    verdicts = _judge(tmp_path, runner)
    assert len(runner.prompts) == 1
    parsed = sharedevidence.parse_select_evidence(COMPLETE_SELECT)
    assert {g: (v.keep, v.reason, v.failed) for g, v in verdicts.items()} == {
        g: (v.keep, v.reason, v.failed) for g, v in parsed.items()}


# --------------------------------------------------------------------------- #
# Near-leaf reconcile
# --------------------------------------------------------------------------- #


def _cluster(views=("O", "O")):
    rows = [_nl_row("Synthetic", leaf, view, f"Outlook {i}")
            for i, (leaf, view) in enumerate(zip(["US Treasuries", "Intermediate US Treasuries"], views))]
    taxonomy = load_taxonomy()
    clusters = reconcile.build_clusters(rows, reconcile.generate_candidates(rows, taxonomy), taxonomy)
    assert len(clusters) == 1
    return clusters


def _nearleaf(*clusters):
    return json.dumps({"clusters": [{"cluster_id": cid, "groups": groups} for cid, groups in clusters]})


def _merge(canonical="US Treasuries", primary=None):
    return [{"member_row_ids": [0, 1], "relationship": "same_claim", "canonical_leaf": canonical,
             "primary_row_id": primary, "reason": "same call"}]


SINGLES = [{"member_row_ids": [0], "relationship": "distinct", "reason": "separate"},
           {"member_row_ids": [1], "relationship": "distinct", "reason": "separate"}]


def _judge_nearleaf(tmp_path, runner, clusters):
    return reconcile.nearleaf_verdicts(clusters, runner=runner, context=_context(tmp_path, "reconcile_nearleaf"),
                                       **KWARGS)


def test_nearleaf_parser_checks_canonical_leaf_against_member_rows():
    rows = [{"row_id": i, "leaf": leaf, "view": "O"} for i, leaf in enumerate(("Leaf A", "Leaf B", "Leaf C"))]
    inputs = {"clusters": [{"cluster_id": 0, "rows": rows, "leaves": [{"label": r["leaf"]} for r in rows]}]}
    parser = reconcile._complete_nearleaf_parser(inputs)
    merge = {"member_row_ids": [0, 1], "relationship": "same_claim", "canonical_leaf": "Leaf C"}
    single = {"member_row_ids": [2], "relationship": "distinct"}
    with pytest.raises(ValueError, match="member rows"):
        parser(_nearleaf((0, [merge, single])))
    assert parser(_nearleaf((0, [{**merge, "canonical_leaf": "Leaf B"}, single])))[0].groups[0].canonical_leaf == "Leaf B"


@pytest.mark.parametrize("views, incomplete, problem", [
    (("O", "O"), _nearleaf(), "missing [0]"),
    (("O", "O"), _nearleaf((0, SINGLES), (0, SINGLES)), "duplicate cluster_id"),
    (("O", "O"), _nearleaf((0, SINGLES), (3, SINGLES)), "not submitted [3]"),
    (("O", "O"), _nearleaf((0, SINGLES[:1])), "partition"),
    (("O", "O"), _nearleaf((0, SINGLES + SINGLES[:1])), "partition"),
    (("O", "O"), _nearleaf((0, _merge("Japan Equities"))), "canonical_leaf"),
    (("O", "U"), _nearleaf((0, _merge())), "primary_row_id"),
    (("O", "U"), _nearleaf((0, _merge(primary=4))), "primary_row_id"),
])
def test_nearleaf_repairs_an_incomplete_response(tmp_path, views, incomplete, problem):
    complete = _nearleaf((0, _merge(primary=0)))
    runner = _runner(incomplete, complete)
    verdicts = _judge_nearleaf(tmp_path, runner, _cluster(views))
    assert len(runner.prompts) == 2 and problem in runner.prompts[1]
    assert not verdicts[0].failed
    assert verdicts[0].groups == reconcile.parse_nearleaf(complete)[0].groups


def test_nearleaf_incomplete_after_repairs_is_needs_human(tmp_path):
    clusters = _cluster()
    runner = _runner(_nearleaf((0, SINGLES[:1])))
    verdicts = _judge_nearleaf(tmp_path, runner, clusters)
    assert len(runner.prompts) == 3
    assert verdicts[0].failed and verdicts[0].reason == reconcile._NL_FAILED_REASON
    decision = reconcile.apply_cluster(clusters[0], verdicts[0], load_taxonomy())
    assert decision.action_bucket == "needs_human"
    assert all(row is not None and row["review_flag"] == "review" for row in decision.emit.values())


@pytest.mark.parametrize("views, raw", [
    (("O", "O"), _nearleaf((0, SINGLES))),
    (("O", "O"), _nearleaf((0, _merge()))),
    (("O", "U"), _nearleaf((0, _merge("Intermediate US Treasuries", primary=1)))),
])
def test_nearleaf_complete_response_is_unchanged(tmp_path, views, raw):
    clusters = _cluster(views)
    runner = _runner(raw)
    verdicts = _judge_nearleaf(tmp_path, runner, clusters)
    assert len(runner.prompts) == 1
    expected = reconcile.parse_nearleaf(raw)[0]
    assert (verdicts[0].groups, verdicts[0].failed) == (expected.groups, False)
    taxonomy = load_taxonomy()
    applied = reconcile.apply_cluster(clusters[0], verdicts[0], taxonomy)
    direct = reconcile.apply_cluster(clusters[0], expected, taxonomy)
    assert (applied.emit, applied.action_bucket, applied.failures) == (direct.emit, direct.action_bucket,
                                                                        direct.failures)


def _exact_distinct(clusters):
    """Mark both rows as stances the exact pass kept distinct."""
    [cluster] = clusters
    rows = tuple(replace(row, distinct_decisions=frozenset({"exact-distinct"})) for row in cluster.rows)
    return [replace(cluster, rows=rows)]


@pytest.mark.parametrize("views, incomplete, repairs", [
    # Different views: a merge must name a primary among its members, even for
    # rows that apply time later keeps distinct because the exact pass did.
    (("O", "U"), _nearleaf((0, _merge())), True),
    # One view: a merge needs no primary, so the response is accepted as given.
    (("O", "O"), _nearleaf((0, _merge())), False),
])
def test_nearleaf_primary_rule_ignores_exact_distinctions(tmp_path, views, incomplete, repairs):
    clusters = _exact_distinct(_cluster(views))
    complete = _nearleaf((0, _merge(primary=0)))
    runner = _runner(incomplete, complete)
    verdicts = _judge_nearleaf(tmp_path, runner, clusters)
    assert len(runner.prompts) == (2 if repairs else 1)
    if repairs:
        assert "primary_row_id" in runner.prompts[1]
    assert not verdicts[0].failed
    decision = reconcile.apply_cluster(clusters[0], verdicts[0], load_taxonomy())
    # Apply time still keeps the exact pass's distinct stances apart.
    assert decision.action_bucket == "kept"
    assert all(row is not None for row in decision.emit.values()) and len(decision.emit) == 2
    assert [group.member_row_ids for group in decision.applied_groups] == [(0,), (1,)]


# --------------------------------------------------------------------------- #
# Qualifier page checks: one attempt per page, no rate-limit retry
# --------------------------------------------------------------------------- #


def test_rate_limited_qualifier_page_check_is_not_retried(tmp_path, monkeypatch):
    monkeypatch.setattr(llm.time, "sleep", lambda _: pytest.fail("a page check must not wait to retry"))
    pdf = tmp_path / "synthetic.pdf"
    pdf.write_bytes(b"%PDF synthetic fake runner input")
    context = _context(tmp_path, "visual_verifier")
    calls = []

    def runner(command, prompt):
        calls.append(prompt)
        raise cli_transport.RateLimited("synthetic usage limit", delay=30)

    stats = {}
    verify = run._make_qualifier_page_verifier("s1", runner=runner, context=context, stats=stats, **KWARGS)
    with pytest.raises(cli_transport.RateLimited):
        verify(pdf, 1, ("A synthetic qualifier quote.",))
    assert len(calls) == 1 and stats == {"qualifier_page_attempts": 1}
    assert _statuses(context) == ["runner_error"]


def test_other_stages_keep_their_rate_limit_retry(tmp_path, monkeypatch):
    waits = []
    monkeypatch.setattr(llm.time, "sleep", waits.append)
    calls = []

    def runner(command, prompt):
        calls.append(prompt)
        if len(calls) == 1:
            raise cli_transport.RateLimited("synthetic usage limit", delay=30)
        return subprocess.CompletedProcess(command, 0, _verdicts(0), "")

    (verdicts, failure), context = _check(tmp_path, runner, count=1)
    assert failure is None and sorted(verdicts) == [0]
    assert len(calls) == 2 and waits == [30]
    assert _statuses(context) == ["rate_limited", "success"]


def test_rate_limit_then_two_incomplete_responses_fail_after_three_attempts(tmp_path, monkeypatch):
    waits = []
    monkeypatch.setattr(llm.time, "sleep", waits.append)
    calls = []

    def runner(command, prompt):
        calls.append(prompt)
        if len(calls) == 1:
            raise cli_transport.RateLimited("synthetic usage limit", delay=30)
        return subprocess.CompletedProcess(command, 0, _verdicts(0), "")

    (verdicts, failure), context = _check(tmp_path, runner)
    # The rate limit used one of the default three attempts, so a single repair remained.
    assert verdicts == {} and failure.reason_code == "checker_error"
    assert len(calls) == 3 and waits == [30] and calls[0] == calls[1] != calls[2]
    assert _statuses(context) == ["rate_limited", "parse_error", "parse_error"]
