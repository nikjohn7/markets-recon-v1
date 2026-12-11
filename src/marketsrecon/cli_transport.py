"""Default model transport: one Claude or Codex CLI process per request.

Every launch runs from a fresh private working folder that is removed after
the call, receives a small allowlisted environment and the prompt on stdin,
and uses the reviewed flags for its engine and route:

- ``text``: no tools and no files.
- ``scoped_pdf`` (Claude): a call with a complete PDF page scope may read only
  a scoped copy of the PDF in which the requested pages are visible at their
  physical positions. The prompt names the copy instead of the original.
- ``page_images`` (Codex): the same calls attach labelled page images, which
  are the only files in the working folder. The prompt starts with a notice
  that maps images to physical page numbers.
- ``document_read`` (Claude): a summary digest may read only a private copy of
  its whole native document.

Page routes copy the PDF privately, check it against the hash the call
recorded, and attach the requested pages in ascending order.

The transport checks each request against fixed size limits before launch and
checks each returned stream for a complete, unmodified generation. Job state,
usage, recording and retries stay with the caller (``llm.call_parsed``).
"""

from __future__ import annotations

import errno
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from marketsrecon import llm_watchdog, page_render
from marketsrecon.page_render import IMAGE_MAX_PAGES
from marketsrecon.recording import RecordingError, VisualPdfRequest

CODEX_HOME_ENV = "CODEX_HOME"
ENV_ALLOWLIST = ("HOME", "USER", "LOGNAME", "PATH", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE")
CLAUDE_ENV = {
    "CLAUDE_CODE_MAX_RETRIES": "0",
    "CLAUDE_CODE_NONSTREAMING_TIMEOUT_RETRIES": "0",
    "CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK": "1",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    "DISABLE_AUTOUPDATER": "1",
    "CLAUDE_CODE_DISABLE_ULTRATHINK": "1",
}
OUTPUT_TOKEN_ENV = "CLAUDE_CODE_MAX_OUTPUT_TOKENS"
TEXT_OUTPUT_TOKENS = 128_000
READ_OUTPUT_TOKENS = 32_000
TEXT_TURNS = 1
READ_TURNS = 12
CLAUDE_COMPACTION = 975_000

CODEX_DISABLED = (
    "apps", "apps_mcp_path_override", "browser_annotation_api", "browser_use", "browser_use_external",
    "browser_use_full_cdp_access", "code_mode", "code_mode_host", "computer_use", "goals", "hooks",
    "image_generation", "incremental_tools", "incremental_tools_legacy", "js_repl", "mcp_lazy_stdio_startup",
    "memories", "multi_agent", "multi_agent_v2", "plugins", "remote_plugin", "shell_snapshot", "shell_tool",
    "skill_search", "sleep_tool", "tool_suggest", "unbounded_connection_retries", "unified_exec",
    "unified_exec_tty", "view_image",
)
CODEX_CONFIG = (
    'model_provider="openai"', 'forced_login_method="chatgpt"', 'web_search="disabled"',
    "mcp_servers={}", "model_context_window=500000", "model_auto_compact_token_limit=475000",
    "project_doc_max_bytes=0", "check_for_update_on_startup=false",
)
CODEX_PDF_REFERENCE = "the attached rendered physical pages"
CODEX_GLOBAL_INSTRUCTIONS = ("AGENTS.md", "AGENTS.override.md")
# Codex reports these startup diagnostics as error items; each is accepted
# once, directly after the thread starts, and only as the whole message. The
# first one names the Codex configuration file under the local home folder.
CODEX_STARTUP_NOTICES = (
    re.compile(re.escape(
        "Under-development features enabled: skip_host_skill_discovery. Under-development features are "
        "incomplete and may behave unpredictably. To suppress this warning, set "
        "`suppress_unstable_features_warning = true` in ") + r"/[^\n]+/config\.toml\."),
    re.compile(re.escape(
        "Code Mode is unavailable because code-mode host is disabled. Code mode will fail closed; "
        "enable `features.code_mode_host` and install `codex-code-mode-host`.")),
)
CODEX_STDERR_PROBLEMS = re.compile(
    r"fallback|falling back|rerout|truncat|compact|transport retry|reconnect|(?:context|output)[- _](?:window|limit|exceed)",
    re.IGNORECASE,
)

# Request-size limits. Prompt bytes are an upper bound for prompt tokens.
LEDGER_BYTES = 96_000
STDIN_BYTES = 840_000
HEADROOM_TOKENS = 40_000
TOKENS_PER_PAGE = 5_000
CODEX_OUTPUT_RESERVE = 128_000
CODEX_CONTEXT = 475_000
IMAGE_MAX_BYTES = 30_000_000
API_REQUEST_BYTES = 128_000_000
CHECKER_CANDIDATES = 384
REPAIR_RESPONSE_BYTES = 300_000
REPAIR_ERROR_BYTES = 4_000
ARGV_HEADROOM_BYTES = 16_384

RATE_LIMIT_PATTERN = re.compile(r"rate[_ -]limit|usage[_ -]limit|too many requests|hit your limit", re.IGNORECASE)
STATUS_429_PATTERN = re.compile(r"\b429\b")
STATUS_FIELDS = ("status", "status_code", "api_error_status")
RETRY_AFTER_PATTERN = re.compile(r"retry[-_ ]after[\s\"':=]+(\d+)", re.IGNORECASE)
DEFAULT_RATE_LIMIT_DELAY = 60

CALL_DIR_PLACEHOLDER = "$CALL_DIR"
_SAFE_READ_PATH = re.compile(r"/[A-Za-z0-9._/-]+")
_TRUNCATED = {"max_tokens", "model_context_window_exceeded", "length"}
_COMPLETE = {"end_turn", "stop_sequence"}


class CallRejected(RuntimeError):
    """The transport refused one request; the call fails without a retry."""


class TransportStop(RecordingError):
    """A request the transport must never send; stops the whole processing unit.

    It derives from ``RecordingError`` so stage handlers that degrade one
    chunk or check re-raise it instead.
    """


class ProviderCheckError(RuntimeError):
    """The provider stream does not show one complete, unmodified generation."""


class RateLimited(RuntimeError):
    """The provider refused the request for a rate or usage limit."""

    def __init__(self, message: str, delay: int):
        super().__init__(message)
        self.delay = delay


@dataclass(frozen=True, slots=True)
class TransportRequest:
    engine: str
    model: str | None
    effort: str | None
    command: tuple[str, ...]
    prompt: str
    stage: str
    visual_pdf: VisualPdfRequest | None = None
    document_read: Path | None = None
    input_file_hashes: Mapping[str, str] = field(default_factory=dict)
    inputs: Mapping[str, Any] = field(default_factory=dict)
    memory: str | None = None
    repair: tuple[str, str] | None = None  # (previous response, validation error)


@dataclass(frozen=True, slots=True)
class ProviderOutput:
    """A reply the transport already unwrapped: answer text, usage, cost and provider error.

    ``usage`` holds token counts under the recorded names; ``raw_usage`` is
    the provider's own usage object. Unknown values are ``None``.
    """

    text: str
    usage: dict[str, Any] | None
    raw_usage: Any = None
    cost: float | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class TransportResult:
    completed: subprocess.CompletedProcess[str]
    transport: dict[str, Any]
    error: str | None = None
    # Set by transports whose stdout is not a CLI stream (the direct API transport).
    output: ProviderOutput | None = None


def _is_429(value: Any) -> bool:
    return (type(value) is int and value == 429) or (isinstance(value, str) and value.strip() == "429")


def _error_texts(event: dict[str, Any]) -> tuple[list[str], bool]:
    """Provider error strings in one error event, and whether a status field is 429."""
    texts = []
    if isinstance(event.get("result"), str):
        texts.append(event["result"])
    if isinstance(event.get("message"), str):
        texts.append(event["message"])
    error = event.get("error")
    if isinstance(error, str):
        texts.append(error)
    statuses = [event.get(field) for field in STATUS_FIELDS]
    if isinstance(error, dict):
        if isinstance(error.get("message"), str):
            texts.append(error["message"])
        statuses += [error.get(field) for field in STATUS_FIELDS]
    return texts, any(_is_429(status) for status in statuses)


def rate_limit_delay(stdout: str | None, stderr: str | None) -> int | None:
    """Seconds to wait when diagnostics report a rate limit; never reads model prose.

    The diagnostics are stderr and every stdout JSON line that is an error event.
    Rate-limit wording counts anywhere in a serialized error event. A bare 429
    counts only in stderr, an event's error strings or an explicit status field,
    so a number such as a duration never matches.
    """
    events, numeric_texts, status_429 = [stderr or ""], [stderr or ""], False
    for line in (stdout or "").split("\n"):
        try:
            event = json.loads(line)
        except (TypeError, ValueError, RecursionError):
            continue
        if isinstance(event, dict) and (event.get("type") in {"error", "turn.failed"} or event.get("is_error") is True):
            event_texts, event_429 = _error_texts(event)
            numeric_texts += event_texts
            status_429 |= event_429
            events.append(json.dumps(event))
    diagnostics = "\n".join(events)
    if not (status_429 or RATE_LIMIT_PATTERN.search(diagnostics)
            or STATUS_429_PATTERN.search("\n".join(numeric_texts))):
        return None
    retry = RETRY_AFTER_PATTERN.search(diagnostics)
    return max(1, int(retry[1])) if retry else DEFAULT_RATE_LIMIT_DELAY


def _json_bytes(value: str) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8")) - 2


def attached_pages(visual: VisualPdfRequest) -> tuple[int, ...]:
    """The pages a page route attaches: the requested pages, ascending and unique."""
    return tuple(sorted(set(visual.requested_pages)))


def _document_bytes(path: Path) -> int:
    try:
        return Path(path).stat().st_size
    except OSError as exc:
        raise TransportStop(f"the document to read is unavailable: {type(exc).__name__}") from None


def request_route(request: TransportRequest) -> str:
    """The delivery route a request needs: text, a page route, or a whole-document read."""
    if request.document_read is not None:
        return "document_read"
    visual = request.visual_pdf
    if visual is not None and visual.page_scope_complete and visual.requested_pages:
        return "scoped_pdf" if request.engine == "claude" else "page_images"
    return "text"


def _json_escaped(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)[1:-1]


def rewrite_path(prompt: str, original: Path, replacement: str) -> str:
    """Replace every form of ``original`` in the prompt; the path must appear.

    The raw and JSON-escaped forms of the given, absolute and resolved path
    are replaced in one pass, longest first, so a replacement that contains a
    shorter form is never rewritten again.
    """
    original = Path(original)
    escaped = _json_escaped(replacement)
    forms: dict[str, str] = {}
    for value in (str(original.resolve()), str(original.absolute()), str(original)):
        forms.setdefault(value, replacement)
        forms.setdefault(_json_escaped(value), escaped)
    present = sorted((form for form in forms if form in prompt), key=len, reverse=True)
    if not present:
        raise TransportStop("the request does not name the file the transport would attach")
    pattern = re.compile("|".join(re.escape(form) for form in present))
    return pattern.sub(lambda match: forms[match.group(0)], prompt)


def page_image_notice(pages: tuple[int, ...]) -> str:
    """The notice that starts a prompt with attached page images and maps them to physical pages."""
    ordered = ", ".join(str(page) for page in pages)
    return ("The only PDF material available is the attached page images, in order. "
            f"Physical PDF page numbers are {ordered}. Each image is labelled at the top. "
            "Use these physical page numbers as locators. Read the attachments directly.\n\n")


def codex_image_prompt(prompt: str, pdf: Path, pages: tuple[int, ...]) -> str:
    return page_image_notice(pages) + rewrite_path(prompt, pdf, CODEX_PDF_REFERENCE)


def screen_request(request: TransportRequest, route: str) -> None:
    """Request screens that do not depend on how the request is delivered.

    A checker request with too many or reordered candidates and an oversized
    repair payload must never be sent and stop the processing unit; an
    oversized source ledger fails the call.
    """
    if request.stage == "checker" and isinstance(request.inputs.get("candidates"), list):
        candidates = request.inputs["candidates"]
        if (len(candidates) > CHECKER_CANDIDATES
                or [row.get("index") if isinstance(row, dict) else None for row in candidates]
                != list(range(len(candidates)))):
            raise TransportStop(f"checker request exceeds {CHECKER_CANDIDATES} candidates or is out of order")
    if request.repair is not None:
        previous, error = request.repair
        if _json_bytes(previous) > REPAIR_RESPONSE_BYTES or _json_bytes(error) > REPAIR_ERROR_BYTES:
            raise TransportStop("repair request exceeds its payload limit")
    if route != "document_read" and request.memory is not None and len(request.memory.encode("utf-8")) > LEDGER_BYTES:
        raise CallRejected("source ledger exceeds the byte limit")


def claude_command(binary: str, request: TransportRequest, read_path: str | None) -> list[str]:
    if read_path is None:
        tools, turns = ["--tools", ""], TEXT_TURNS
    else:
        if not _SAFE_READ_PATH.fullmatch(read_path):
            raise TransportStop("the private read path cannot be expressed as a file permission")
        tools, turns = ["--tools", "Read", "--allowedTools", f"Read(/{read_path})"], READ_TURNS
    settings = json.dumps({"disableAllHooks": True, "autoMemoryEnabled": False, "switchModelsOnFlag": False,
                           "availableModels": [request.model]}, separators=(",", ":"))
    base = list(request.command[1:-1])  # canonical options without the binary and prompt
    command = [binary, *base, *tools, "--permission-mode", "dontAsk", "--setting-sources", "",
               "--settings", settings, "--disallowedTools", "mcp__*", "--safe-mode", "--disable-slash-commands",
               "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--no-session-persistence",
               "--max-turns", str(turns), "--input-format", "text", "--autocompact", str(CLAUDE_COMPACTION)]
    return llm_watchdog.streaming_command(command, engine="claude")


def codex_command(binary: str, request: TransportRequest, images: tuple[str, ...] = ()) -> list[str]:
    command = [binary, "-a", "never", "exec", "--strict-config", "--ignore-user-config", "--ignore-rules",
               "--ephemeral", "--json", "--skip-git-repo-check", "--sandbox", "read-only", "-m", str(request.model)]
    if request.effort is not None:
        command += ["-c", f'model_reasoning_effort="{request.effort}"']
    command += ["--enable", "skip_host_skill_discovery"]
    for feature in CODEX_DISABLED:
        command += ["--disable", feature]
    for setting in CODEX_CONFIG:
        command += ["-c", setting]
    for image in images:
        command += ["--image", image]
    return [*command, "--", "-"]


def _stop_reasons(stdout: str) -> list[str]:
    reasons = []
    for line in stdout.split("\n"):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError as exc:
            raise ProviderCheckError("Claude stream contains a non-JSON line") from exc
        if not isinstance(event, dict):
            raise ProviderCheckError("Claude stream contains a non-object event")
        if event.get("type") == "system" and event.get("subtype") == "compact_boundary":
            raise ProviderCheckError("provider compacted the request during the session")
        inner = event.get("event") if event.get("type") == "stream_event" else event
        if not isinstance(inner, dict):
            continue
        if inner.get("type") == "message_delta":
            reason = (inner.get("delta") or {}).get("stop_reason")
        elif inner.get("type") == "assistant":
            reason = (inner.get("message") or {}).get("stop_reason")
        else:
            reason = inner.get("stop_reason")
        if isinstance(reason, str):
            reasons.append(reason)
    return reasons


def check_claude_output(stdout: str, model: str, turns_cap: int, per_turn_output: int) -> dict[str, Any] | None:
    """Fail unless a successful result shows one complete generation by ``model``."""
    result = llm_watchdog.claude_result(stdout)
    if not isinstance(result, dict) or result.get("is_error") is not False:
        return None  # The caller reports a missing or failed result as a provider error.
    reasons = _stop_reasons(stdout)
    if _TRUNCATED & set(reasons):
        raise ProviderCheckError("provider generation was truncated at its output or context limit")
    turns = result.get("num_turns")
    if (result.get("permission_denials") or not isinstance(result.get("modelUsage"), dict)
            or set(result["modelUsage"]) != {model} or type(turns) is not int or not 1 <= turns <= turns_cap
            or not reasons or reasons[-1] not in _COMPLETE):
        raise ProviderCheckError("provider result lacks the approved model, turn count, tool scope or a complete generation")
    output = (result.get("usage") or {}).get("output_tokens")
    if output is not None and (type(output) is not int or not 0 <= output <= turns * per_turn_output):
        raise ProviderCheckError("provider-reported output tokens exceed the output limit")
    return {"turns": turns, "stop_reasons": reasons, "output_tokens": output}


def check_codex_output(stdout: str, stderr: str, model: str) -> dict[str, Any] | None:
    """Fail unless the stream holds exactly one tool-free turn by ``model``."""
    try:
        events = [json.loads(line) for line in stdout.split("\n") if line.strip()]
    except ValueError as exc:
        raise ProviderCheckError("invalid Codex event stream") from exc
    if not all(isinstance(event, dict) for event in events):
        raise ProviderCheckError("invalid Codex event stream")
    if any(event.get("type") in {"error", "turn.failed"} for event in events):
        return None  # The caller reports the provider's own error.
    kept, notices = [], []
    for event in events:
        item = event.get("item")
        if (len(kept) == 1 and kept[0].get("type") == "thread.started" and event.get("type") == "item.completed"
                and isinstance(item, dict) and item.get("type") == "error" and isinstance(item.get("message"), str)):
            matched = [index for index, pattern in enumerate(CODEX_STARTUP_NOTICES) if pattern.fullmatch(item["message"])]
            if not matched or matched[0] in notices:
                raise ProviderCheckError("Codex reported an unapproved startup error")
            notices.append(matched[0])
            continue
        kept.append(event)
    kinds = [event.get("type") for event in kept]
    if (kinds[:2] != ["thread.started", "turn.started"] or kinds[-1:] != ["turn.completed"]
            or kinds.count("turn.started") != 1 or kinds.count("turn.completed") != 1):
        raise ProviderCheckError("Codex did not complete exactly one turn")
    answers = 0
    for event in kept[2:-1]:
        if event.get("type") not in {"item.started", "item.updated", "item.completed"}:
            raise ProviderCheckError("unexpected Codex event in the turn")
        item = event.get("item")
        if not isinstance(item, dict) or item.get("type") not in {"agent_message", "reasoning"}:
            raise ProviderCheckError("Codex used a tool or emitted an unapproved item")
        if item["type"] == "agent_message" and event["type"] == "item.completed":
            if not isinstance(item.get("text"), str) or not item["text"].strip():
                raise ProviderCheckError("Codex returned an empty answer")
            answers += 1
    if not answers:
        raise ProviderCheckError("Codex did not return an answer")
    if any(event.get("model", model) != model for event in kept):
        raise ProviderCheckError("Codex reported a different model")
    if CODEX_STDERR_PROBLEMS.search(stderr or ""):
        raise ProviderCheckError("Codex reported a fallback, compaction or output problem")
    usage = kept[-1].get("usage")
    output = usage.get("output_tokens") if isinstance(usage, dict) and any(usage.values()) else None
    if output is not None and (type(output) is not int or not 0 <= output < CODEX_OUTPUT_RESERVE):
        raise ProviderCheckError("Codex reached or exceeded the output reserve")
    return {"turns": 1, "startup_notices": len(notices), "output_tokens": output}


def _argv_bytes(argv: list[str], env: Mapping[str, str]) -> int:
    return (sum(len(os.fsencode(arg)) + 1 for arg in argv)
            + sum(len(os.fsencode(f"{key}={value}")) + 1 for key, value in env.items()))


def _stdin_bytes(prompt: str) -> int:
    if "\x00" in prompt:
        raise TransportStop("the prompt contains a NUL character")
    return len(prompt.encode("utf-8"))


class CliTransport:
    """Run one request through the engine CLI; inject ``launch`` to fake the process."""

    def __init__(
        self,
        *,
        launch: Callable[..., Any] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        scratch_root: Path | None = None,
        binaries: Mapping[str, str] | None = None,
        environ: Mapping[str, str] | None = None,
        on_start: Callable[[int], None] | None = None,
    ):
        self.launch = launch
        self.sleep = sleep
        self.scratch_root = scratch_root
        self.binaries = {"claude": "claude", "codex": "codex", **(binaries or {})}
        self.environ = environ
        self.on_start = on_start

    # Requests -----------------------------------------------------------------

    def _environment(self, engine: str, route: str) -> dict[str, str]:
        source = os.environ if self.environ is None else self.environ
        env = {key: source[key] for key in ENV_ALLOWLIST if key in source}
        if engine == "codex" and source.get(CODEX_HOME_ENV):
            # The home that _check_codex_home screened is the one Codex must use.
            env[CODEX_HOME_ENV] = source[CODEX_HOME_ENV]
        if engine == "claude":
            tokens = TEXT_OUTPUT_TOKENS if route == "text" else READ_OUTPUT_TOKENS
            env.update(CLAUDE_ENV, **{OUTPUT_TOKEN_ENV: str(tokens)})
        return env

    def _check_codex_home(self) -> None:
        source = os.environ if self.environ is None else self.environ
        homes = []
        if source.get(CODEX_HOME_ENV):
            homes.append(Path(source[CODEX_HOME_ENV]))
        if source.get("HOME"):
            homes.append(Path(source["HOME"]) / ".codex")
        if not homes:
            raise TransportStop("Codex needs HOME to use the signed-in account")
        for home in homes:
            for name in CODEX_GLOBAL_INSTRUCTIONS:
                path = home / name
                if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_size)):
                    raise TransportStop(f"Codex global instructions are present in {name}; empty or remove them")

    def check_request(self, request: TransportRequest) -> None:
        """Checks that need no files or process; run before a call is reserved."""
        engine, route = request.engine, request_route(request)
        if engine not in ("claude", "codex"):
            raise TransportStop(f"no CLI transport for engine {engine!r}")
        if not request.model:
            raise TransportStop(f"{engine} transport requires an explicit model")
        if route == "document_read" and engine != "claude":
            raise TransportStop("whole-document reads use the Claude transport")
        if engine == "codex":
            self._check_codex_home()
        screen_request(request, route)
        prompt_bytes = _stdin_bytes(request.prompt)
        pages = len(attached_pages(request.visual_pdf)) if route in ("scoped_pdf", "page_images") else 0
        if route == "page_images" and pages > IMAGE_MAX_PAGES:
            raise CallRejected(f"Codex page images exceed {IMAGE_MAX_PAGES} pages")
        if engine == "claude" and route == "document_read":
            self._claude_size(prompt_bytes, 0, document_bytes=_document_bytes(request.document_read))
        elif engine == "claude":
            self._claude_size(prompt_bytes, pages)
        else:
            self._codex_size(prompt_bytes, pages, 0)
        binary = self.binaries[engine]
        argv = (claude_command(binary, request, "/" + "x" * 64 if route != "text" else None)
                if engine == "claude" else codex_command(binary, request, tuple("x" * 25 for _ in range(pages))))
        self._check_argv(argv, self._environment(engine, route))

    @staticmethod
    def _claude_size(prompt_bytes: int, pages: int, *, document_bytes: int | None = None) -> dict[str, int]:
        """Screen one Claude request: the stdin limit, then a single-read context bound.

        A whole-document read counts the document's file bytes toward the
        context bound as an upper bound for its tokens; the stdin limit covers
        the prompt bytes sent on stdin only. Page and document reads run with the
        read output limit, so they reserve that limit rather than the text one.
        """
        is_read = bool(pages) or document_bytes is not None
        per_turn = READ_OUTPUT_TOKENS if is_read else TEXT_OUTPUT_TOKENS
        single_read = prompt_bytes + (document_bytes or 0) + HEADROOM_TOKENS + per_turn + pages * TOKENS_PER_PAGE
        if prompt_bytes > STDIN_BYTES:
            raise CallRejected("Claude prompt exceeds the stdin byte limit")
        if single_read >= CLAUDE_COMPACTION:
            raise CallRejected("Claude request exceeds the single-read context screen")
        size = {"stdin_bytes": prompt_bytes, "estimated_context_upper": single_read}
        if document_bytes is not None:
            size["document_bytes"] = document_bytes
        return size

    @staticmethod
    def _codex_size(prompt_bytes: int, pages: int, image_bytes: int) -> dict[str, int]:
        context = prompt_bytes + HEADROOM_TOKENS + CODEX_OUTPUT_RESERVE + pages * TOKENS_PER_PAGE
        if (pages > IMAGE_MAX_PAGES or image_bytes > IMAGE_MAX_BYTES or prompt_bytes > STDIN_BYTES
                or context > CODEX_CONTEXT):
            raise CallRejected("Codex prompt or page images exceed the request size limit")
        return {"stdin_bytes": prompt_bytes, "image_bytes": image_bytes, "estimated_context_upper": context}

    @staticmethod
    def _check_argv(argv: list[str], env: Mapping[str, str]) -> int:
        size = _argv_bytes(argv, env)
        if size + ARGV_HEADROOM_BYTES > os.sysconf("SC_ARG_MAX"):
            raise TransportStop("CLI arguments and environment exceed the system limit")
        return size

    # Launch -------------------------------------------------------------------

    def run_request(self, request: TransportRequest) -> TransportResult:
        self.check_request(request)
        route = request_route(request)
        # Resolve the folder so the prompt path, the read rule and the
        # placeholder agree where the temporary folder is a symlink.
        scratch = Path(tempfile.mkdtemp(prefix="marketsrecon-call-", dir=self.scratch_root)).resolve()
        facts: dict[str, Any] = {"mode": "subscription", "provider": f"{request.engine}-cli",
                                 "route": route, "prompt_transport": "stdin"}
        try:
            os.chmod(scratch, 0o700)
            cwd, files = scratch / "cwd", scratch / "files"
            cwd.mkdir(mode=0o700)
            files.mkdir(mode=0o700)
            if request.engine == "claude":
                argv, outbound = self._prepare_claude(request, route, files, facts)
            else:
                argv, outbound = self._prepare_codex(request, route, files, cwd, facts)
            env = self._environment(request.engine, route)
            facts["argv_bytes"] = self._check_argv(argv, env)
            placeholder = str(scratch)
            facts.update(
                argv=[arg.replace(placeholder, CALL_DIR_PLACEHOLDER) for arg in argv],
                cwd=f"{CALL_DIR_PLACEHOLDER}/cwd", env_keys=sorted(env),
                output_token_limit=int(env[OUTPUT_TOKEN_ENV]) if OUTPUT_TOKEN_ENV in env else None,
                cwd_files=sorted(path.name for path in cwd.iterdir()),
            )
            facts["provider_prompt_sha256"] = _sha_text(outbound)
            completed = llm_watchdog.run_cli(argv, engine=request.engine, cwd=cwd, env=env, launch=self.launch,
                                             on_start=self.on_start, stdin_prompt=outbound)
            completed = subprocess.CompletedProcess(list(request.command), completed.returncode,
                                                    completed.stdout, completed.stderr)
            return TransportResult(completed, facts, self._check_output(request, route, completed, facts))
        except BaseException as exc:
            # Interrupts keep the facts too, so the attempt record shows what was launched.
            try:
                exc.transport = facts
            except AttributeError:
                pass
            raise
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    def _check_output(self, request, route, completed, facts) -> str | None:
        if completed.returncode != 0:
            return None
        try:
            if request.engine == "claude":
                checked = check_claude_output(completed.stdout or "", request.model,
                                              TEXT_TURNS if route == "text" else READ_TURNS,
                                              facts["output_token_limit"])
            else:
                checked = check_codex_output(completed.stdout or "", completed.stderr or "", request.model)
        except ProviderCheckError as exc:
            return str(exc)
        if checked is not None:
            facts["provider_check"] = checked
        return None

    def _prepare_claude(self, request, route, files, facts) -> tuple[list[str], str]:
        binary, prompt = self.binaries["claude"], request.prompt
        read_path = None
        if route == "scoped_pdf":
            visual = request.visual_pdf
            pages = self._page_facts(visual, facts)
            source = self._recorded_pdf(visual.pdf_path, files, request.input_file_hashes)
            scoped = files / "document.pdf"
            try:
                facts["scoped_pdf_sha256"] = page_render.scoped_pdf(source, pages, scoped)
            except page_render.PageRenderError as exc:
                raise CallRejected(str(exc)) from exc
            facts["attached_pages"] = list(pages)
            read_path = str(scoped)
            prompt = rewrite_path(prompt, visual.pdf_path, read_path)
            size = self._claude_size(_stdin_bytes(prompt), len(pages))
            size["request_bytes"] = 6 * size["stdin_bytes"] + (4 * scoped.stat().st_size + 2) // 3 + 200_000
            if size["request_bytes"] > API_REQUEST_BYTES:
                raise CallRejected("scoped PDF request exceeds the provider request size limit")
        elif route == "document_read":
            original = Path(request.document_read)
            copy = files / f"document{original.suffix.lower()}"
            facts["document_sha256"] = self._private_copy(original, copy, request.input_file_hashes)
            read_path = str(copy)
            prompt = rewrite_path(prompt, original, read_path)
            size = self._claude_size(_stdin_bytes(prompt), 0, document_bytes=copy.stat().st_size)
        else:
            size = self._claude_size(_stdin_bytes(prompt), 0)
        facts["request_size"] = size
        return claude_command(binary, request, read_path), prompt

    def _prepare_codex(self, request, route, files, cwd, facts) -> tuple[list[str], str]:
        names: tuple[str, ...] = ()
        prompt, image_bytes, pages = request.prompt, 0, ()
        if route == "page_images":
            visual = request.visual_pdf
            pages = self._page_facts(visual, facts)
            source = self._recorded_pdf(visual.pdf_path, files, request.input_file_hashes)
            try:
                rendered = page_render.render_page_images(source, pages, files)
            except page_render.PageRenderError as exc:
                raise CallRejected(str(exc)) from exc
            for image in rendered:
                target = cwd / image.path.name
                try:
                    os.link(image.path, target, follow_symlinks=False)
                except OSError as exc:
                    if exc.errno != errno.EXDEV:
                        raise
                    shutil.copyfile(image.path, target)
                if page_render.file_sha256(target) != image.sha256:
                    raise CallRejected("an attached page image changed before launch")
            names = tuple(image.path.name for image in rendered)
            image_bytes = sum(image.bytes for image in rendered)
            facts["attached_pages"] = list(pages)
            facts["images"] = [{"name": image.path.name, "page": image.page, "sha256": image.sha256,
                                "width": image.width, "height": image.height, "bytes": image.bytes}
                               for image in rendered]
            prompt = codex_image_prompt(prompt, visual.pdf_path, pages)
        facts["request_size"] = self._codex_size(_stdin_bytes(prompt), len(pages), image_bytes)
        return codex_command(self.binaries["codex"], request, names), prompt

    @staticmethod
    def _page_facts(visual: VisualPdfRequest, facts: dict[str, Any]) -> tuple[int, ...]:
        facts["requested_pages"] = list(visual.requested_pages)
        facts["render_libraries"] = page_render.library_versions()
        return attached_pages(visual)

    @staticmethod
    def _copy_recorded(original: Path, copy: Path, expected: Mapping[str, str], label: str) -> tuple[str, str]:
        """Copy a recorded input privately; return (recorded hash, hash of the copy)."""
        original = Path(original)
        recorded = expected.get(str(original.resolve()))
        if recorded is None:
            raise TransportStop(f"the {label} must be a recorded input file")
        try:
            with original.open("rb") as source, os.fdopen(
                os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb",
            ) as target:
                shutil.copyfileobj(source, target)
        except FileNotFoundError:
            raise TransportStop(f"the {label} is missing") from None
        return recorded, page_render.file_sha256(copy)

    @staticmethod
    def _recorded_pdf(original: Path, files: Path, expected: Mapping[str, str]) -> Path:
        """A private copy of the PDF, which must match the hash the call recorded for it."""
        copy = files / "source.pdf"
        recorded, digest = CliTransport._copy_recorded(original, copy, expected, "PDF to attach")
        if digest != recorded:
            raise TransportStop("the PDF changed after the call recorded its hash")
        return copy

    @staticmethod
    def _private_copy(original: Path, copy: Path, expected: Mapping[str, str]) -> str:
        recorded, digest = CliTransport._copy_recorded(original, copy, expected, "document to read")
        if digest != recorded:
            raise TransportStop("the document changed after its hash was recorded")
        return digest


def _sha_text(value: str) -> str:
    import hashlib

    return hashlib.sha256(value.encode("utf-8")).hexdigest()
