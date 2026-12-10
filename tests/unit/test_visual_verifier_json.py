"""Visual verifier responses may wrap their one JSON object in prose."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from marketsrecon import run
from marketsrecon.llm import parse_quote_visual_verification, parse_single_json_object

QUOTES = ("first quote", "second quote")
QUALIFIER_OBJECT = {
    "judgments": [
        {"quote_id": 0, "judgment": "present_verbatim"},
        {"quote_id": 1, "judgment": "absent"},
    ]
}
QUALIFIER_JSON = json.dumps(QUALIFIER_OBJECT)
QUALIFIER_EXPECTED = {"first quote": "present_verbatim", "second quote": "absent"}
CALL_JSON = '{"judgment": "present_paraphrase"}'


def _qualifier_parser():
    captured = {}

    def fake_call_parsed(*args, parser, **kwargs):
        captured["parser"] = parser
        return SimpleNamespace(payload={})

    context = mock.MagicMock()
    context.record_dir = Path("unused")
    with mock.patch.object(run, "_project_qualifier_page", return_value=Path("page.pdf")), \
            mock.patch.object(run, "call_parsed", side_effect=fake_call_parsed):
        verify = run._make_qualifier_page_verifier(
            "source-1", engine="codex", model="m", effort="high", runner=None,
            context=context, stats={},
        )
        verify(Path("doc.pdf"), 9, QUOTES)
    return captured["parser"]


def _wrappings(body: str) -> dict[str, str]:
    fenced = f"```json\n{body}\n```"
    return {
        "bare_only": body,
        "fenced_only": fenced,
        "plain_fence_only": f"```\n{body}\n```",
        "fenced_text_after": f"{fenced}\n\nThe quote appears on page 9 in the footnote.",
        "fenced_text_before": f"I checked the page image carefully.\n\n{fenced}",
        "fenced_text_both": f"Checked the page.\n{fenced}\nDone; see line 3.",
        "bare_text_after": f"{body}\nThe quote is on page 9.",
        "bare_text_before": f"Result follows: {body}",
        "bare_text_both": f"Result: {body} (page 9).",
        "stray_braces": f"The marker {{x}} and {{ not json }} appear.\n{fenced}\nClosing }} brace {{",
    }


# --- helper -------------------------------------------------------------------

@pytest.mark.parametrize("name,text", sorted(_wrappings(QUALIFIER_JSON).items()))
def test_helper_returns_the_single_object(name, text):
    assert parse_single_json_object(text) == QUALIFIER_OBJECT


@pytest.mark.parametrize("text", [
    "",
    "no json here",
    "braces {but not json}",
    "[1, 2, 3]",
    '[{"judgment": "absent"}]',
    '"a string"',
    "42",
    "```json\n[]\n```",
    '{"judgment": "absent"',
])
def test_helper_rejects_text_without_a_top_level_object(text):
    with pytest.raises(ValueError):
        parse_single_json_object(text)


@pytest.mark.parametrize("text", [
    '{"a": 1} {"b": 2}',
    '```json\n{"a": 1}\n```\nThat is, {"a": 1}.',
    'First {"a": 1}, then ```json\n{"b": 2}\n```',
])
def test_helper_rejects_two_top_level_objects(text):
    with pytest.raises(ValueError):
        parse_single_json_object(text)


@pytest.mark.parametrize("text", [
    '{"envelope":{"judgment":"absent"},}',
    '{"envelope": {"judgment": "absent"}',
    'Result: {"envelope": {"judgment": "absent"}, oops} done',
    '[{"judgment": "absent"},]',
    '{"note": "a } in a string", "inner": {"judgment": "absent"},}',
    'Use { carefully.\n```json\n{"judgment": "absent"}\n```',
])
def test_helper_never_takes_an_object_nested_in_a_malformed_container(text):
    with pytest.raises(ValueError):
        parse_single_json_object(text)


def test_helper_skips_bracketed_prose_and_finds_the_later_object():
    text = 'Format {judgment: "x"} and [see page] then {"judgment": "absent"} ok.'
    assert parse_single_json_object(text) == {"judgment": "absent"}


def test_helper_counts_nested_objects_and_braces_in_strings_once():
    text = 'Answer: {"outer": {"inner": {"x": "{not} {an object}"}}, "list": [{"y": 1}]} end'
    assert parse_single_json_object(text) == {
        "outer": {"inner": {"x": "{not} {an object}"}}, "list": [{"y": 1}],
    }


def test_helper_matches_json_loads_for_entire_json_responses():
    for body in (QUALIFIER_JSON, CALL_JSON, json.dumps({"k": [1.5, None, True, "s"]}, indent=2)):
        assert parse_single_json_object(body) == json.loads(body)
        assert parse_single_json_object(f"```json\n{body}\n```") == json.loads(body)


# --- qualifier page verifier parser --------------------------------------------

@pytest.mark.parametrize("name,text", sorted(_wrappings(QUALIFIER_JSON).items()))
def test_qualifier_parser_accepts_wrapped_object(name, text):
    assert _qualifier_parser()(text) == QUALIFIER_EXPECTED


@pytest.mark.parametrize("text", [
    "The quotes are on page 9.",
    f"{QUALIFIER_JSON}\n\nRepeated: {QUALIFIER_JSON}",
    f"```json\n{QUALIFIER_JSON}\n```\n```json\n{QUALIFIER_JSON}\n```",
])
def test_qualifier_parser_rejects_zero_or_two_objects(text):
    with pytest.raises(ValueError):
        _qualifier_parser()(text)


@pytest.mark.parametrize("payload", [
    {"judgments": [{"quote_id": 0, "judgment": "absent"}], "note": "extra key"},
    {"results": []},
    {"judgments": {"quote_id": 0, "judgment": "absent"}},
    {"judgments": [{"quote_id": 0, "judgment": "absent", "page": 9}]},
    {"judgments": [{"quote_id": 0, "judgment": "maybe"}]},
    {"judgments": [{"quote_id": 2, "judgment": "absent"}]},
    {"judgments": [{"quote_id": -1, "judgment": "absent"}]},
    {"judgments": [{"quote_id": True, "judgment": "absent"}]},
    {"judgments": [{"quote_id": 0, "judgment": "absent"}, {"quote_id": 0, "judgment": "absent"}]},
])
def test_qualifier_parser_keeps_schema_checks(payload):
    text = f"Here is my answer.\n```json\n{json.dumps(payload)}\n```\nPage 9."
    with pytest.raises(ValueError):
        _qualifier_parser()(text)


# --- call quote verifier parser ------------------------------------------------

@pytest.mark.parametrize("name,text", sorted(_wrappings(CALL_JSON).items()))
def test_call_parser_accepts_wrapped_object(name, text):
    assert parse_quote_visual_verification(text) == "present_paraphrase"


@pytest.mark.parametrize("text", [
    "The quote is absent.",
    f"{CALL_JSON} and again {CALL_JSON}",
    '```json\n{"judgment": "absent"}\n```\nNot {"judgment": "present_verbatim"}',
])
def test_call_parser_rejects_zero_or_two_objects(text):
    with pytest.raises(ValueError):
        parse_quote_visual_verification(text)


@pytest.mark.parametrize("payload", [
    {"verdict": "absent"},
    {"judgment": "maybe"},
    {"judgment": None},
])
def test_call_parser_keeps_schema_checks(payload):
    text = f"Checked.\n```json\n{json.dumps(payload)}\n```\nPage 9."
    with pytest.raises(ValueError):
        parse_quote_visual_verification(text)
