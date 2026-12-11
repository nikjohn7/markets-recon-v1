"""Dashboard model choice: mismatched models are refused, and each step lists only its family's models."""
from __future__ import annotations

import dataclasses
import re

import pytest

from marketsrecon import batch
from marketsrecon.batch_plan import BatchError, ModelSettings, default_extraction_settings
from marketsrecon.llm import CLAUDE_MODELS, CODEX_MODELS
from tests.app_support import make_client, page_token
from tests.summary_support import DEFAULT_SOURCES, ExtractionRunner, write_sources


def _options(html: str, name: str) -> list[str]:
    match = re.search(rf'<select[^>]*name="{name}"[^>]*>(.*?)</select>', html, re.S)
    assert match, f"no select named {name}"
    return re.findall(r'<option value="([^"]+)"', match.group(1))


def test_mismatched_models_are_rejected_and_dropdowns_list_only_their_family(tmp_path, monkeypatch):
    sources = write_sources(tmp_path / "sources", DEFAULT_SOURCES)
    production = default_extraction_settings()

    wrong_checker = dataclasses.replace(production, checker=ModelSettings("claude", "gpt-6.2-sol", "high"))
    with pytest.raises(BatchError) as refused:
        batch.plan(sources, tmp_path / "checker-job", settings=wrong_checker)
    assert "checker step" in str(refused.value) and "not a Claude model" in str(refused.value)

    wrong_extraction = dataclasses.replace(production, analyze=ModelSettings("codex", "claude-opus-5-5", "high"))
    with pytest.raises(BatchError):
        batch.plan(sources, tmp_path / "extraction-job", settings=wrong_extraction)

    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-test-key")
    with pytest.raises(BatchError) as refused:
        batch.plan(sources, tmp_path / "api-job", gpt_access="api", api_models={"analyze": "anthropic/claude-opus-5-5"})
    assert "is a Claude model" in str(refused.value)

    client, _ = make_client(tmp_path, ExtractionRunner(DEFAULT_SOURCES))
    uploads = [("files", ("sources.csv", sources.read_bytes(), "text/csv"))]
    uploads += [("files", (path.name, path.read_bytes(), "text/markdown"))
                for path in sorted((sources.parent / "markdown").glob("*.md"))]
    token = page_token(client.get("/").text)
    created = client.post("/batches", data={"csrf_token": token, "name": "Synthetic models"},
                          files=uploads, follow_redirects=False)
    assert created.status_code == 303, created.text
    bid = re.fullmatch(r"/batches/([0-9a-f]{12})/setup", created.headers["location"]).group(1)

    saved = client.post(f"/batches/{bid}/models", data={
        "csrf_token": token, "model_profile": "custom", "claude_access": "subscription", "gpt_access": "subscription",
        "family_checker": "gpt", "shown_family_checker": "claude", "model_checker": "claude-opus-5-5",
    }, follow_redirects=False)
    assert saved.status_code == 303, saved.text

    setup = client.get(f"/batches/{bid}/setup")
    assert setup.status_code == 200
    assert _options(setup.text, "model_checker") == list(CODEX_MODELS)
    assert _options(setup.text, "model_arbiter") == list(CLAUDE_MODELS)
    assert "Differs from the recommended settings; results may differ from earlier batches." in setup.text
