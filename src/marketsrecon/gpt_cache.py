"""Cache controls for optimized requests to OpenAI Chat Completions."""

from hashlib import sha256
from typing import Any

OPENAI_API_URL = "https://api.openai.com/v1"

# Chat Completions supports explicit breakpoints for GPT-5.6 and later.
# Match documented model IDs exactly so custom IDs keep provider defaults.
# https://developers.openai.com/api/docs/guides/prompt-caching
_EXPLICIT_MODELS = frozenset({
    "gpt-5.6", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna",
    "gpt-6-astra", "gpt-6-sol", "gpt-6-luna", "gpt-6.1-sol", "gpt-6.1-terra",
    "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.3-astra",
})
_ROUTING_KEY_MODELS = frozenset({
    "gpt-5.2", "gpt-5.4", "gpt-5.4-mini", "gpt-5.4-nano", "gpt-5.5", "gpt-5.5-2026-04-23",
})


def api_options(
    base_url: str, model_id: str, reusable: str, content: str | list[dict[str, Any]],
) -> tuple[str | list[dict[str, Any]], dict[str, Any]]:
    """Return user content and cache parameters for a stable request prefix."""
    if not reusable or base_url not in (OPENAI_API_URL, OPENAI_API_URL + "/"):
        return content, {}
    if model_id not in _EXPLICIT_MODELS and model_id not in _ROUTING_KEY_MODELS:
        return content, {}

    if isinstance(content, str):
        prompt, attachments = content, []
    elif content and content[0].get("type") == "text":
        prompt, attachments = content[0]["text"], content[1:]
    else:
        return content, {}
    if not prompt.startswith(reusable):
        return content, {}

    if model_id in _ROUTING_KEY_MODELS:
        return content, {"prompt_cache_key": sha256(reusable.encode("utf-8")).hexdigest()}

    parts = [{"type": "text", "text": reusable, "prompt_cache_breakpoint": {"mode": "explicit"}}]
    dynamic = prompt[len(reusable):]
    if dynamic:
        parts.append({"type": "text", "text": dynamic})
    parts.extend(attachments)
    return parts, {"prompt_cache_options": {"mode": "explicit"}}
