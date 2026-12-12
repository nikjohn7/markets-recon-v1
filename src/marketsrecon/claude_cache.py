"""Provider request options for reusable Claude instructions."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from marketsrecon.transport_inputs import TransportStop

# Native Messages API IDs with verified cache support. Stage overrides use
# the same check against the resolved ID that will actually be sent.
_CACHE_MODELS = frozenset({"claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-2"})
_SYSTEM_PROMPT_FILE = "system-prompt.txt"


def cli_options(files: Path | None, reusable: str) -> list[str]:
    """Append fixed instructions to the default system prompt."""
    if not reusable:
        return []
    path = f"$CALL_DIR/files/{_SYSTEM_PROMPT_FILE}"
    if files is not None:
        target = files / _SYSTEM_PROMPT_FILE
        try:
            with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
                stream.write(reusable.encode("utf-8"))
        except OSError:
            raise TransportStop("could not write the private system prompt file") from None
        path = str(target)
    return ["--exclude-dynamic-system-prompt-sections", "--append-system-prompt-file", path]


def api_options(model_id: str, reusable: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return the system block and its recordable cache settings."""
    if not reusable:
        return {}, {}
    block: dict[str, Any] = {"type": "text", "text": reusable}
    settings: dict[str, Any] = {}
    if model_id in _CACHE_MODELS:
        # The provider enforces its token minimum and reports actual cache
        # usage. A breakpoint here covers only the fixed instructions.
        control = {"type": "ephemeral", "ttl": "5m"}
        block["cache_control"] = control
        settings["cache_control"] = dict(control)
    return {"system": [block]}, settings
