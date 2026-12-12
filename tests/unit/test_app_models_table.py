"""Models table: Recommended settings, All GPT and All Claude switch back and forth; GPT rows offer a model list."""
from __future__ import annotations

import html
import json
import re

from marketsrecon.app import model_choice
from marketsrecon.app.storage import DataDir
from marketsrecon.llm import CLAUDE_MODELS, CODEX_MODELS
from tests.app_support import make_client, page_token, seed_finished_batch
from tests.summary_support import DEFAULT_SOURCES, ExtractionRunner, write_sources


def _select(page: str, name: str) -> tuple[list[str], str | None]:
    """(option values, selected value) of the select named `name`."""
    match = re.search(rf'<select[^>]*name="{name}"[^>]*>(.*?)</select>', page, re.S)
    assert match, f"no select named {name}"
    options = re.findall(r'<option value="([^"]*)"', match.group(1))
    selected = re.search(r'<option value="([^"]*)"[^>]*selected', match.group(1))
    return options, selected.group(1) if selected else None


def _table(page: str, stages) -> dict[str, tuple[str, str]]:
    """Stage -> (family, model) as the page shows them."""
    return {stage: (_select(page, f"family_{stage}")[1], _select(page, f"model_{stage}")[1]) for stage in stages}


def _expected(preset: str, stages) -> dict[str, tuple[str, str]]:
    return {stage: (choice["family"], choice["model"])
            for stage, choice in model_choice.preset_steps(preset, stages).items()}


def test_presets_switch_back_and_forth_and_gpt_rows_offer_a_list(tmp_path):
    client, data_dir = make_client(tmp_path, ExtractionRunner(DEFAULT_SOURCES))
    sources = write_sources(tmp_path / "upload", DEFAULT_SOURCES)
    uploads = [("files", ("sources.csv", sources.read_bytes(), "text/csv"))]
    uploads += [("files", (path.name, path.read_bytes(), "text/markdown"))
                for path in sorted((sources.parent / "markdown").glob("*.md"))]
    token = page_token(client.get("/").text)
    created = client.post("/batches", data={"csrf_token": token}, files=uploads, follow_redirects=False)
    bid = re.fullmatch(r"/batches/([0-9a-f]{12})/setup", created.headers["location"]).group(1)
    stages = model_choice.BATCH_STEPS

    page = client.get(f"/batches/{bid}/setup").text
    assert _table(page, stages) == _expected("recommended", stages)
    assert "Production profile" not in page and "Update models" not in page
    for label in ("Recommended settings", "All Claude", "All GPT"):
        assert label in page
    assert "Find views" in page and "A second model re-reads each finding against the document." in page
    data = json.loads(html.unescape(re.search(r'data-models="([^"]+)"', page).group(1)))
    assert {stage: (choice["family"], choice["model"]) for stage, choice in data["presets"]["gpt"].items()} == \
        _expected("gpt", stages)

    for preset in ("gpt", "claude", "recommended", "gpt", "recommended", "claude"):
        saved = client.post(f"/batches/{bid}/models", data={"csrf_token": token, "preset": preset},
                            follow_redirects=False)
        assert saved.status_code == 303, saved.text
        page = client.get(f"/batches/{bid}/setup").text
        assert _table(page, stages) == _expected(preset, stages), preset
        differs = "Differs from the recommended settings; results may differ from earlier batches." in page
        assert differs == (preset != "recommended"), preset
        if preset == "gpt":
            for stage in stages:
                assert _select(page, f"model_{stage}")[0] == list(CODEX_MODELS)
        if preset == "claude":
            for stage in stages:
                assert _select(page, f"model_{stage}")[0] == list(CLAUDE_MODELS)

    # GPT by API keeps a list and adds "Other" for a typed provider model name.
    client.post(f"/batches/{bid}/models", data={"csrf_token": token, "preset": "gpt", "gpt_access": "api"},
                follow_redirects=False)
    page = client.get(f"/batches/{bid}/setup").text
    options, selected = _select(page, "model_analyze")
    assert options == [*CODEX_MODELS, model_choice.OTHER] and selected == "gpt-6.2-sol"
    typed = client.post(f"/batches/{bid}/models", data={
        "csrf_token": token, "family_analyze": "gpt", "shown_family_analyze": "gpt",
        "model_analyze": model_choice.OTHER, "model_other_analyze": "example-provider/gpt-6.2-sol",
    }, follow_redirects=False)
    assert typed.status_code == 303
    page = client.get(f"/batches/{bid}/setup").text
    assert _select(page, "model_analyze")[1] == model_choice.OTHER
    assert 'value="example-provider/gpt-6.2-sol"' in page

    # The summary form offers the same buttons for its two steps.
    finished, _ = seed_finished_batch(data_dir, DEFAULT_SOURCES, ExtractionRunner(DEFAULT_SOURCES))
    summary_stages = model_choice.SUMMARY_STEPS
    page = client.get(f"/batches/{finished}/summaries").text
    assert _table(page, summary_stages) == _expected("recommended", summary_stages)
    for preset in ("gpt", "claude", "recommended"):
        page = client.post(f"/batches/{finished}/summaries", data={
            "csrf_token": token, "through": "binder", "preset": preset,
        }).text
        assert _table(page, summary_stages) == _expected(preset, summary_stages), preset
    assert not DataDir(data_dir).batch(finished).get("summaries")  # the buttons start nothing
