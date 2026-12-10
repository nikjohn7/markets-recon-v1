"""Common engine settings and JSON framing; stage defaults stay with callers."""
from __future__ import annotations

def resolve_engine_settings(engine: str, model: str | None, effort: str | None) -> tuple[str, str]:
    """Validate and resolve the per-run model/effort so every run states them.

    claude: model is required (alias like ``fable``/``opus``/``sonnet`` or a
    full name) so a run never silently inherits the CLI's settings default.
    codex: model defaults to ``DEFAULT_CODEX_MODEL`` when omitted and must be a
    member of the codex allowlist otherwise. effort is required for both engines
    and must be a level the engine accepts (the codex floor is ``low`` - no
    ``minimal``).
    """
    from marketsrecon.llm import ENGINE_CONFIGS, resolve_codex_model

    if engine == "codex":
        model = resolve_codex_model(model)  # None → default; off-list → error
    elif not model:
        raise ValueError("--model is required with --engine claude (e.g. fable, opus, sonnet)")

    efforts = ENGINE_CONFIGS[engine].efforts
    if not effort:
        raise ValueError(f"--effort is required; {engine} accepts: {', '.join(efforts)}")
    if effort not in efforts:
        raise ValueError(f"unknown {engine} effort {effort!r}; accepts: {', '.join(efforts)}")
    return model, effort


def resolve_model(engine: str, model: str | None, default_model: str | None) -> str | None:
    """Fill the caller's default for a non-codex engine; preserve explicit models."""
    if engine == "codex":
        return model
    return model if model is not None else default_model


def extract_json(raw_response: str) -> str:
    stripped = raw_response.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        return "\n".join(lines).strip()
    return stripped
