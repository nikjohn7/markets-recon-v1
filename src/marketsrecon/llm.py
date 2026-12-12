"""Swappable headless LLM subprocess adapter.

Both engines take a per-call model + reasoning effort. Codex is no longer pinned
to one model: a codex call selects any model in ``CODEX_MODELS`` (default
``DEFAULT_CODEX_MODEL``), exactly as a claude call selects a claude model. The
codex effort floor is ``low`` - ``minimal`` is never emitted (see ``CODEX_EFFORTS``).
"""

from __future__ import annotations

import json
import math
import re
import subprocess
import hashlib
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from marketsrecon.engine_settings import extract_json
from marketsrecon import cli_transport
from marketsrecon.cli_transport import CliTransport, TransportRequest
from marketsrecon.llm_watchdog import claude_result
from marketsrecon.schemas import CandidateCall, CheckVerdict, QualifierOnly, SchemaError
from marketsrecon import provenance
from marketsrecon.prompt_layout import optimized_digest_template, optimized_prompt
from marketsrecon.recording import (
    SCHEMA_VERSION, RecordingContext, RecordingError, content_hash, jsonable,
    require_context, write_attempt,
)


Runner = Callable[[list[str], str], subprocess.CompletedProcess[str]]
_UNSET: Any = object()


# The Codex CLI exposes several models; a task selects one exactly as it selects
# a claude model. A codex call with model=None uses DEFAULT_CODEX_MODEL and emits
# a command line byte-identical to the old single-pin behavior; a model outside
# CODEX_MODELS raises. Adding the next model drop is a one-line edit here.
CODEX_MODELS = ("gpt-5.5", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna", "gpt-6-luna", "gpt-6.1-terra", "gpt-6.2-sol")
DEFAULT_CODEX_MODEL = "gpt-5.5"
# The Claude models a plan step may choose, by subscription or API. Engine
# commands still accept any Claude alias or name; plans accept only these.
CLAUDE_MODELS = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5")

# Reasoning efforts accepted for codex across every model. `minimal` is
# deliberately excluded - the floor is `low` (project decision; minimal also
# cannot web-search: API 400). gpt-5.5 additionally supports minimal at the CLI,
# but we never emit it.
CODEX_EFFORTS = ("low", "medium", "high", "xhigh")


def resolve_codex_model(model: str | None) -> str:
    """The effective codex model for a call: the default when omitted, otherwise
    the validated allowlist member. Raises (listing the allowlist) on an off-list
    model, in the explicit style of the former pin check."""
    if model is None:
        return DEFAULT_CODEX_MODEL
    if model not in CODEX_MODELS:
        valid = ", ".join(CODEX_MODELS)
        raise ValueError(f"unknown codex model {model!r}; expected one of {valid}")
    return model


@dataclass(frozen=True, slots=True)
class EngineConfig:
    name: str
    command_prefix: tuple[str, ...]
    efforts: tuple[str, ...]

    def command(
        self,
        prompt: str,
        *,
        model: str | None = None,
        effort: str | None = None,
    ) -> list[str]:
        args = list(self.command_prefix)
        if self.name == "codex":
            args += ["--json"]
            # Headless readers must return the extraction/review JSON, not a
            # later answer to an interactive Stop hook (e.g. a STATE.md nudge).
            # Scope this to this process; leave user config and sandbox intact.
            args += ["-c", "features.hooks=false"]
            args += ["-m", model or DEFAULT_CODEX_MODEL]
            if effort is not None:
                args += ["-c", f'model_reasoning_effort="{effort}"']
        else:
            args += ["--output-format", "json"]
            if model is not None:
                args += ["--model", model]
            if effort is not None:
                args += ["--effort", effort]
        args.append(prompt)
        return args


ENGINE_CONFIGS = {
    "claude": EngineConfig("claude", ("claude", "-p"), ("low", "medium", "high", "xhigh", "max")),
    "codex": EngineConfig("codex", ("codex", "exec"), CODEX_EFFORTS),
}


@dataclass(frozen=True, slots=True)
class LLMCallResult:
    candidates: list[CandidateCall]
    summary: str
    raw_response: str
    engine: str
    attempts: int
    record_paths: tuple[Path, ...] = ()
    qualifier_only: tuple[QualifierOnly, ...] = ()


@dataclass(frozen=True, slots=True)
class ParsedCallResult:
    """Result of a call parsed by a step-specific parser (checker, arbiter)."""

    payload: Any
    raw_response: str
    engine: str
    attempts: int
    record_paths: tuple[Path, ...] = ()


class LLMParseError(ValueError):
    """Raised when the LLM response remains invalid after repair attempts."""


def call(
    prompt_file: str | Path,
    inputs: dict[str, Any],
    *,
    engine: str,
    model: str | None = None,
    effort: str | None = None,
    max_repair_attempts: int = 2,
    runner: Runner | None = None,
    template_vars: dict[str, Any] | None = None,
    context: RecordingContext | None = None,
    qualifier_mode: bool = False,
    rate_limit_retries: int = 1,
) -> LLMCallResult:
    """Call one engine with fresh subprocess context and parse candidate JSON.

    template_vars fill ``{{name}}`` placeholders in the prompt body before the
    machine-readable inputs are appended - the seam for injecting large context
    (locked taxonomy, few-shot brain, rolling memory, the chunk itself) that
    should read as prose rather than escaped JSON. The API port fills the same
    placeholders in the same prompt file.

    model/effort select the underlying model and its reasoning effort. Codex
    accepts any model in CODEX_MODELS (model=None → DEFAULT_CODEX_MODEL; an
    off-list model raises); claude accepts an alias or full model name. The
    default CLI transport requires an explicit Claude model, because it checks
    that the reply came from that model; an omitted Claude model is accepted
    only by an injected runner.
    """
    result = call_parsed(
        prompt_file,
        inputs,
        engine=engine,
        model=model,
        effort=effort,
        max_repair_attempts=max_repair_attempts,
        runner=runner,
        template_vars=template_vars,
        parser=parse_qualifier_response if qualifier_mode else parse_response,
        context=context,
        rate_limit_retries=rate_limit_retries,
    )
    candidates, summary = result.payload
    qualifier_only = _parse_qualifier_only(json.loads(extract_json(result.raw_response))) if qualifier_mode else ()
    return LLMCallResult(candidates, summary, result.raw_response, engine, result.attempts, result.record_paths,
                         qualifier_only)


def call_parsed(
    prompt_file: str | Path,
    inputs: dict[str, Any],
    *,
    engine: str,
    model: str | None = None,
    effort: str | None = None,
    max_repair_attempts: int = 2,
    repair_format: str = "JSON",
    runner: Runner | None = None,
    template_vars: dict[str, Any] | None = None,
    parser: Callable[[str], Any],
    context: RecordingContext | None = None,
    rate_limit_retries: int = 1,
    rate_limit_restarts: bool = False,
    sleep: Callable[[float], None] | None = None,
) -> ParsedCallResult:
    """Like ``call`` but with a step-specific response parser (checker/arbiter).

    The parser receives the response text and must raise on contract violations.
    The repair prompt and final parse error name the expected ``repair_format``.

    A call makes at most ``1 + max_repair_attempts`` attempts, and a
    rate-limited attempt uses one of them. A rate-limited attempt is recorded
    with status ``rate_limited`` and the wait; while an attempt remains and
    fewer than ``rate_limit_retries`` waits were taken, the initial prompt runs
    again as the next attempt after ``sleep``, even when the limited attempt
    was a repair. So after a rate limit one fewer attempt remains, and a call
    with no repairs is never retried.

    With ``rate_limit_restarts`` a rate limit instead restarts the call, up to
    ``rate_limit_retries`` times: after the wait the initial prompt runs again
    as the next attempt with a fresh ``1 + max_repair_attempts`` budget.

    Every attempt is recorded and takes its own reservation. No wait follows
    a rate limit that is not retried. ``sleep`` defaults to a transport-aware
    runner's ``sleep``, else ``time.sleep``.
    """
    config = ENGINE_CONFIGS.get(engine)
    if config is None:
        valid = ", ".join(sorted(ENGINE_CONFIGS))
        raise ValueError(f"unknown LLM engine {engine!r}; expected one of {valid}")
    if engine == "codex":
        # Validate + normalize the model: off-list raises, None → default.
        model = resolve_codex_model(model)
    if effort is not None and effort not in config.efforts:
        valid = ", ".join(config.efforts)
        raise ValueError(f"unknown {engine} effort {effort!r}; expected one of {valid}")

    context = require_context(context)
    if isinstance(max_repair_attempts, bool) or not isinstance(max_repair_attempts, int) or max_repair_attempts < 0:
        raise ValueError("max_repair_attempts must be a non-negative integer")
    if isinstance(rate_limit_retries, bool) or not isinstance(rate_limit_retries, int) or rate_limit_retries < 0:
        raise ValueError("rate_limit_retries must be a non-negative integer")
    prompt_path = Path(prompt_file)
    prompt_bytes = prompt_path.read_bytes()
    template = prompt_bytes.decode("utf-8")
    optimized = context.request_settings is not None
    reusable = ""
    if optimized:
        layout = optimized_digest_template(template) if context.stage == "digest" else template
        reusable, dynamic = optimized_prompt(layout, template_vars, inputs)
        prompt = reusable + dynamic
    else:
        base_prompt = _fill_template(template, template_vars)
        prompt = _compose_prompt(base_prompt, inputs)
    try:
        input_file_hashes = {str(path.resolve()): hashlib.sha256(path.read_bytes()).hexdigest()
                             for path in context.input_files}
        version = provenance.collect()
        metadata = {
            "schema_version": SCHEMA_VERSION, "run_id": context.run_id, "invocation_id": context.invocation_id,
            "call_id": uuid.uuid4().hex, "source_id": context.source_id,
            "chunk_id": context.chunk_id, "stage": context.stage,
            "upstream_lineage": list(context.upstream_lineage),
            "engine": engine, "model": model, "effort": effort,
            "prompt_file": str(prompt_path.resolve()), "prompt_file_name": prompt_path.name,
            "prompt_file_hash": hashlib.sha256(prompt_bytes).hexdigest(),
            "prompt_template": template, "template_variables": jsonable(template_vars or {}),
            "template_variables_hash": content_hash(template_vars or {}),
            "inputs": jsonable(inputs), "inputs_hash": content_hash(inputs),
            "input_file_hashes": input_file_hashes,
            "implementation_hash": version["implementation"], "code_commit": version["commit"],
            "configuration": {"engine": engine, "model": model, "effort": effort,
                              "max_repair_attempts": max_repair_attempts,
                              "rate_limit_retries": rate_limit_retries,
                              "rate_limit_restarts": rate_limit_restarts},
            "configuration_version": SCHEMA_VERSION,
            "parser": f"{parser.__module__}.{parser.__qualname__}",
        }
        if optimized:
            metadata["configuration"]["request_settings"] = context.request_settings
            prefix = reusable.encode("utf-8")
            metadata["reusable_sha256"] = hashlib.sha256(prefix).hexdigest()
            metadata["reusable_bytes"] = len(prefix)
        metadata["configuration_hash"] = content_hash(metadata["configuration"])
        if context.visual_pdf is not None:
            visual_pdf = context.visual_pdf
            pdf_path = str(visual_pdf.pdf_path.resolve())
            if pdf_path not in input_file_hashes:
                raise ValueError("visual PDF must be included in the recorded input files")
            # The transport updates the delivery route and attached pages. CLI
            # output contains no reliable page-open events.
            metadata["visual_pdf"] = {
                "pdf_path": pdf_path,
                "pdf_sha256": input_file_hashes[pdf_path],
                "transport": "pdf_path",
                "requested_pages": visual_pdf.requested_pages,
                "page_scope_complete": visual_pdf.page_scope_complete,
                "attached_pages": [],
                "opened_pages": None,
            }
        if context.document_read is not None:
            digest = input_file_hashes.get(str(context.document_read.resolve()))
            if digest is None:
                raise ValueError("a document read must be included in the recorded input files")
            if context.document_sha256 is not None and digest != context.document_sha256:
                raise ValueError("the native document no longer matches the authoritative version")
    except (OSError, TypeError, ValueError) as exc:
        raise RecordingError(f"could not capture model-call inputs: {exc}") from exc
    last_error = ""
    raw_response = ""
    record_paths: list[Path] = []
    if runner is None:
        runner = _default_runner
    transport_aware = callable(getattr(type(runner), "run_request", None))
    if sleep is None:
        runner_sleep = getattr(runner, "sleep", None) if transport_aware else None
        sleep = runner_sleep if callable(runner_sleep) else time.sleep
    initial_prompt = prompt
    max_attempts = 1 + max_repair_attempts
    repair: tuple[str, str] | None = None
    rate_limit_waits = 0
    attempt = 0
    budget_start = 1  # first attempt of the current attempt budget

    while True:
        attempt += 1
        command = config.command(prompt, model=model, effort=effort)
        request = None
        if transport_aware:
            request = TransportRequest(
                engine=engine, model=model or (DEFAULT_CODEX_MODEL if engine == "codex" else None),
                effort=effort, command=tuple(command), prompt=prompt,
                stage=context.stage, visual_pdf=context.visual_pdf, document_read=context.document_read,
                input_file_hashes=dict(input_file_hashes), inputs=inputs,
                memory=_memory_text(template_vars), repair=repair, reusable=reusable,
                native_markdown=context.native_markdown,
            )
            check = getattr(runner, "check_request", None)
            if callable(check):
                # Requests the transport would refuse are never reserved or launched.
                try:
                    check(request)
                except Exception as exc:
                    _attach_record_paths(exc, record_paths)
                    raise
        started_at = datetime.now(timezone.utc).isoformat()
        started = time.monotonic()
        record = {
            **metadata, "attempt": attempt, "started_at": started_at,
            "full_prompt": prompt, "command": command,
            "raw_stdout": "", "raw_stderr": "", "exit_code": None,
            "response_text": "", "raw_response_json": None,
            "parsed_payload": None, "parse_error": None, "exception": None,
            "usage": None, "usage_reason": "provider did not report usage",
            "raw_provider_usage": None, "provider_reported_cost_usd": None,
            "estimated_api_equivalent_cost": None, "actual_expenditure": None,
        }
        if "visual_pdf" in metadata:
            record["visual_pdf"] = dict(metadata["visual_pdf"])

        complete_reservation = None
        settled = False  # set once persist() has run for this attempt, so it never runs twice

        def persist(status: str) -> None:
            nonlocal settled
            settled = True
            record["status"] = status
            record["ended_at"] = datetime.now(timezone.utc).isoformat()
            record["duration_seconds"] = time.monotonic() - started
            path = write_attempt(context, record)
            record_paths.append(path)
            if complete_reservation is not None:
                complete_reservation(path, record)

        def rate_limited(delay: int | None) -> bool:
            """Record a rate-limited attempt; True when it is retried after waiting."""
            nonlocal rate_limit_waits, prompt, repair, budget_start
            if delay is None:
                return False
            retry = rate_limit_waits < rate_limit_retries and (
                rate_limit_restarts or attempt - budget_start + 1 < max_attempts)
            record["rate_limit_wait_seconds"] = delay if retry else None
            if not retry:
                return False
            persist("rate_limited")
            rate_limit_waits += 1
            sleep(delay)
            # A retry always restarts from the initial prompt; only a restart
            # also starts a fresh attempt budget.
            prompt, repair = initial_prompt, None
            if rate_limit_restarts:
                budget_start = attempt + 1
            return True

        try:
            if context.reserve_attempt is not None:
                complete_reservation = context.reserve_attempt(context, record)
            transport_error = provider_output = None
            try:
                if request is not None:
                    result = runner.run_request(request)
                    completed, transport_error = result.completed, result.error
                    provider_output = getattr(result, "output", None)
                    _record_transport(record, result.transport)
                elif callable(getattr(type(runner), "run_recorded", None)):
                    # Control harnesses can opt in to the declared attempt inputs.
                    completed = runner.run_recorded(command, prompt, dict(input_file_hashes))
                else:
                    completed = runner(command, prompt)
            except BaseException as exc:
                interrupted = not isinstance(exc, Exception)
                if interrupted and complete_reservation is None:
                    raise
                if isinstance(getattr(exc, "transport", None), dict):
                    _record_transport(record, exc.transport)
                record["raw_stdout"] = _text(getattr(exc, "stdout", None) or getattr(exc, "output", None))
                record["raw_stderr"] = _text(getattr(exc, "stderr", None))
                record["exception"] = {"type": type(exc).__name__, "message": str(exc)}
                record["exit_code"] = getattr(exc, "returncode", None)
                try:
                    text, usage, cost, _ = _provider_output(engine, record["raw_stdout"])
                    _record_usage(record, engine, usage)
                    record["response_text"] = text
                    record["provider_reported_cost_usd"] = cost
                except (ValueError, TypeError, AttributeError):
                    pass  # Preserve partial streams even when their event is incomplete.
                if interrupted:
                    persist("interrupted")
                    _attach_record_paths(exc, record_paths)
                    raise
                if rate_limited(_rate_limit_delay(exc)):
                    continue
                persist("timeout" if isinstance(exc, subprocess.TimeoutExpired) else "runner_error")
                _attach_record_paths(exc, record_paths)
                raise
            record["raw_stdout"] = completed.stdout or ""
            record["raw_stderr"] = completed.stderr or ""
            record["exit_code"] = completed.returncode
            raw_usage = _UNSET
            if provider_output is not None:
                # The transport unwrapped a provider API reply; stdout holds its raw body.
                raw_response, usage, provider_cost, provider_error = (
                    provider_output.text, provider_output.usage, provider_output.cost, provider_output.error)
                raw_usage = provider_output.raw_usage
            else:
                try:
                    raw_response, usage, provider_cost, provider_error = _provider_output(
                        engine, completed.stdout or "", require_claude_result=request is not None,
                    )
                except (ValueError, TypeError, AttributeError):
                    # Malformed event output still becomes a parse failure and is repairable.
                    raw_response, usage, provider_cost, provider_error = completed.stdout or "", None, None, None
            record["response_text"] = raw_response
            _record_usage(record, engine, usage, raw_usage)
            record["provider_reported_cost_usd"] = provider_cost
            if completed.returncode != 0 or provider_error or transport_error:
                if rate_limited(cli_transport.rate_limit_delay(completed.stdout, completed.stderr)):
                    continue
                if transport_error and not provider_error and completed.returncode == 0:
                    record["provider_check_error"] = transport_error
                persist("engine_error")
                exc = RuntimeError(provider_error or transport_error or (completed.stderr or "").strip()
                                   or f"{engine} exited with non-zero status")
                _attach_record_paths(exc, record_paths)
                raise exc
            try:
                try:
                    raw_json = json.loads(extract_json(raw_response))
                    json.dumps(raw_json, allow_nan=False)
                    record["raw_response_json"] = raw_json
                except (json.JSONDecodeError, TypeError, ValueError):
                    pass  # A prose parser (firm pages) legitimately accepts non-JSON.
                payload = parser(raw_response)
            except (json.JSONDecodeError, SchemaError, TypeError, ValueError) as exc:
                last_error = str(exc)
                record["parse_error"] = {"type": type(exc).__name__, "message": last_error}
                persist("parse_error")
                if attempt - budget_start + 1 >= max_attempts:
                    break
                repair = (raw_response, last_error)
                if optimized:
                    _, dynamic = optimized_prompt(layout, template_vars, inputs, repair=repair, repair_format=repair_format)
                    prompt = reusable + dynamic
                else:
                    prompt = _repair_prompt(base_prompt, inputs, raw_response, last_error, repair_format=repair_format)
            except Exception as exc:
                record["parse_error"] = {"type": type(exc).__name__, "message": str(exc)}
                persist("parser_error")
                _attach_record_paths(exc, record_paths)
                raise
            else:
                try:
                    record["parsed_payload"] = jsonable(payload)
                    json.dumps(record["parsed_payload"], allow_nan=False)
                except (TypeError, ValueError) as exc:
                    record["parsed_payload"] = None
                    record["recording_error"] = {"type": type(exc).__name__, "message": str(exc)}
                    persist("recording_error")
                    raise RecordingError(f"could not record parser payload: {exc}") from exc
                persist("success")
                return ParsedCallResult(payload, raw_response, engine, attempt, tuple(record_paths))
        except BaseException as exc:
            # An interrupt after the provider call (or between taking the
            # reservation and the call) still owes the reservation its record.
            if isinstance(exc, Exception) or complete_reservation is None or settled:
                raise
            record["exception"] = record["exception"] or {"type": type(exc).__name__, "message": str(exc)}
            persist("interrupted")
            raise

    exc = LLMParseError(f"invalid LLM {repair_format} after repair attempts: {last_error}")
    _attach_record_paths(exc, record_paths)
    raise exc


def _memory_text(template_vars: dict[str, Any] | None) -> str | None:
    memory = (template_vars or {}).get("memory")
    return memory if isinstance(memory, str) else None


def _rate_limit_delay(exc: BaseException) -> int | None:
    """Rate-limit wait for a failed runner call; transport refusals never retry."""
    if isinstance(exc, cli_transport.RateLimited):
        return max(1, int(exc.delay))
    if isinstance(exc, (cli_transport.CallRejected, RecordingError)):
        return None
    return cli_transport.rate_limit_delay(_text(getattr(exc, "stdout", None) or getattr(exc, "output", None)),
                                          _text(getattr(exc, "stderr", None)))


def _record_transport(record: dict[str, Any], transport: dict[str, Any]) -> None:
    """Keep the transport facts; their artifacts are not recorded input files."""
    record["transport"] = jsonable(transport)
    visual = record.get("visual_pdf")
    if visual is not None:
        route = transport.get("route")
        visual["transport"] = route if route in ("scoped_pdf", "page_images") else "pdf_path"
        visual["attached_pages"] = list(transport.get("attached_pages", []))


def _record_usage(record: dict[str, Any], engine: str, usage: Any, raw: Any = _UNSET) -> None:
    record["raw_provider_usage"] = _safe_provider_usage(usage if raw is _UNSET else raw)
    if engine == "codex" and isinstance(usage, dict) and usage and not any(usage.values()):
        # Codex and some compatible gateways report zeros when they did not measure the turn.
        # Return before cache writes so a reported write cannot make the usage known.
        record["usage"] = None
        record["usage_reason"] = "provider reported only zero token counts; usage is unknown"
        return
    record["usage"] = _reported_tokens(usage)
    provider_usage = usage if raw is _UNSET else raw
    if engine == "codex" and isinstance(provider_usage, dict):
        record["usage"] = with_cache_writes(record["usage"], provider_usage)
    record["usage_reason"] = None if record["usage"] is not None else "provider did not report valid token usage"


def with_cache_writes(usage: dict | None, raw: dict) -> dict | None:
    """Retain GPT cache writes from a CLI turn or compatible API prompt details.

    A write count alone does not make unknown usage known, so the reason for
    missing token counts stays on the record.
    """
    if not usage:
        return usage
    details = raw.get("prompt_tokens_details")
    writes = (details.get("cache_write_tokens") if isinstance(details, dict)
              else raw.get("cache_write_input_tokens"))
    # SDK dumps also include an unset optional field with a null value.
    if writes is None:
        return usage
    if not _valid_reported_number(writes):
        # An invalid write count also makes the uncached remainder unknown.
        return {**usage, "cache_write_tokens": None}
    return {**usage, "cache_write_tokens": writes}


def _attach_record_paths(exc: Exception, paths: list[Path]) -> None:
    """Expose persisted attempts to the stage that handled a failed call."""
    try:
        exc.record_paths = tuple(paths)
    except (AttributeError, TypeError):
        pass


def _text(value: Any) -> str:
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value or ""


def _reported_tokens(usage: Any) -> dict[str, Any] | None:
    if not isinstance(usage, dict):
        return None
    names = ("input_tokens", "output_tokens", "cached_input_tokens", "cache_read_input_tokens",
             "cache_creation_input_tokens", "reasoning_output_tokens", "total_tokens")
    tokens = {key: usage[key] for key in names if key in usage and _valid_reported_number(usage[key])}
    return {"source": "provider_reported", **tokens} if tokens else None


def _valid_reported_number(value: Any) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and (not isinstance(value, float) or math.isfinite(value)) and value >= 0)


def _safe_provider_usage(value: Any) -> Any:
    """Replace invalid JSON numbers with null; raw stdout retains the original envelope."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: _safe_provider_usage(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_safe_provider_usage(item) for item in value]
    return value


def _provider_output(engine: str, stdout: str, *, require_claude_result: bool = False) -> tuple[str, Any, Any, str | None]:
    """Unwrap CLI transport only; retain the original bytes separately in records.

    Plain stdout remains supported for injected runners and older CLI versions.
    Claude's terminal result and Codex's agent_message/turn.completed events
    are transport envelopes, independent of the step parser's domain JSON.
    """
    if engine == "claude":
        value = claude_result(stdout)
        if value is None:
            if require_claude_result:
                return "", None, None, "Claude CLI stream ended without a valid terminal result"
            return stdout, None, None, None
        result = value.get("result", "")
        if not isinstance(result, str):
            result = json.dumps(result, ensure_ascii=False)
        error = str(value.get("errors") or result or "provider reported an error") if value.get("is_error") else None
        cost = value.get("total_cost_usd")
        if not _valid_reported_number(cost):
            cost = None
        return result, value.get("usage"), cost, error
    if engine == "codex":
        events = []
        for line in stdout.split("\n"):
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                return stdout, None, None, None
            if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                return stdout, None, None, None
            events.append(event)
        if events and any(event["type"] in {"thread.started", "turn.started", "turn.completed", "item.completed", "turn.failed", "error"} for event in events):
            messages, usage, error = [], None, None
            for event in events:
                item = event.get("item") or {}
                if not isinstance(item, dict):
                    raise ValueError("invalid Codex event item")
                if event["type"] == "item.completed" and item.get("type") == "agent_message":
                    message = item.get("text", "")
                    if not isinstance(message, str):
                        raise ValueError("invalid Codex agent message")
                    messages.append(message)
                if event["type"] == "turn.completed":
                    usage = event.get("usage")
                if event["type"] in {"turn.failed", "error"}:
                    detail = event.get("error") or event.get("message") or "provider reported an error"
                    error = detail.get("message", str(detail)) if isinstance(detail, dict) else str(detail)
            return messages[-1] if messages else "", usage, None, error
    return stdout, None, None, None


def parse_response(raw_response: str) -> tuple[list[CandidateCall], str]:
    return _parse_response(raw_response, qualifier_mode=False)


def parse_qualifier_response(raw_response: str) -> tuple[list[CandidateCall], str]:
    return _parse_response(raw_response, qualifier_mode=True)


def _parse_response(raw_response: str, *, qualifier_mode: bool) -> tuple[list[CandidateCall], str]:
    payload = json.loads(extract_json(raw_response))
    if not isinstance(payload, dict):
        raise ValueError("LLM response must be a JSON object")
    candidates_raw = payload.get("candidates")
    if not isinstance(candidates_raw, list):
        raise ValueError("LLM response must include a candidates list")
    summary = payload.get("summary", "")
    if not isinstance(summary, str):
        raise ValueError("LLM summary must be a string")
    if qualifier_mode:
        _parse_qualifier_only(payload)
    return [CandidateCall.from_mapping(item, include_qualifiers=qualifier_mode) for item in candidates_raw], summary


def _parse_qualifier_only(payload: dict[str, Any]) -> tuple[QualifierOnly, ...]:
    qualifier_only = payload.get("qualifier_only", [])
    if not isinstance(qualifier_only, list):
        raise SchemaError("qualifier_only must be a list")
    return tuple(QualifierOnly.from_mapping(item) for item in qualifier_only)


def parse_verdicts(raw_response: str) -> list[CheckVerdict]:
    """Parse the checker's response: {"verdicts": [{index, three verdicts, note}]}."""
    payload = json.loads(extract_json(raw_response))
    if not isinstance(payload, dict):
        raise ValueError("checker response must be a JSON object")
    verdicts_raw = payload.get("verdicts")
    if not isinstance(verdicts_raw, list):
        raise ValueError("checker response must include a verdicts list")
    if not all(isinstance(item, dict) for item in verdicts_raw):
        raise ValueError("each checker verdict must be a JSON object")
    return [CheckVerdict.from_mapping(item) for item in verdicts_raw]


def _unique_group_fields(pairs: list[tuple[str, Any]]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("group resolver response contains duplicate fields")
    return fields


def parse_groups(raw_response: str, *, strict: bool = False) -> tuple[list[tuple[list[str], str]], list[str]]:
    """Parse the group resolver's response: {"groups": [...], "unmatched_notes": [...]}."""
    payload = json.loads(extract_json(raw_response), object_pairs_hook=_unique_group_fields if strict else None)
    if not isinstance(payload, dict):
        raise ValueError("group resolver response must be a JSON object")
    if strict and set(payload) != {"groups", "unmatched_notes"}:
        raise ValueError("group resolver response must have groups and unmatched_notes fields")
    groups_raw = payload.get("groups")
    if not isinstance(groups_raw, list):
        raise ValueError("group resolver response must include a groups list")
    groups: list[tuple[list[str], str]] = []
    for item in groups_raw:
        if not isinstance(item, dict):
            raise ValueError("each group must be a JSON object")
        if strict and set(item) != {"source_ids", "note"}:
            raise ValueError("each group must have source_ids and note fields")
        source_ids = item.get("source_ids")
        if (
            not isinstance(source_ids, list)
            or len(source_ids) < 2
            or not all(isinstance(sid, str) and sid.strip() for sid in source_ids)
        ):
            raise ValueError("each group needs source_ids: at least two source-id strings")
        note = item.get("note", "")
        if not isinstance(note, str):
            raise ValueError("group note must be a string")
        if strict and (not note.strip() or len(set(source_ids)) != len(source_ids)):
            raise ValueError("group needs a note and distinct sources")
        groups.append((list(source_ids), note))
    unmatched = payload.get("unmatched_notes", [])
    if not isinstance(unmatched, list) or not all(isinstance(line, str) for line in unmatched):
        raise ValueError("unmatched_notes must be a list of strings")
    if strict and any(not line.strip() for line in unmatched):
        raise ValueError("unmatched notes must be nonempty")
    return groups, unmatched


def parse_arbitration(raw_response: str) -> tuple[int | None, str]:
    """Parse the arbiter's response: {"winning_index": int|null, "reasoning": str}."""
    payload = json.loads(extract_json(raw_response))
    if not isinstance(payload, dict):
        raise ValueError("arbiter response must be a JSON object")
    winning_index = payload.get("winning_index")
    if winning_index is not None and (
        not isinstance(winning_index, int) or isinstance(winning_index, bool) or winning_index < 0
    ):
        raise ValueError("winning_index must be a non-negative integer or null")
    reasoning = payload.get("reasoning")
    if not isinstance(reasoning, str) or not reasoning.strip():
        raise ValueError("arbiter reasoning must be a non-empty string")
    return winning_index, reasoning


def parse_single_json_object(raw_response: str) -> dict[str, Any]:
    """Return the one top-level JSON object in a visual verifier response.

    The object may be fenced or bare, with any prose before or after it.
    Bracketed prose that does not decode as JSON is skipped whole, and values
    nested inside a decoded JSON value are part of that value. Nothing nested
    inside a bracketed span that fails to decode is ever taken as the object,
    so a malformed wrapper such as ``{"envelope": {"judgment": "absent"},}``
    is rejected rather than trusted for its inner object; an opening bracket
    that never closes rejects everything after it. Raises ValueError when the
    text holds no top-level object or more than one.
    """
    decoder = json.JSONDecoder()
    objects: list[dict[str, Any]] = []
    index = 0
    while index < len(raw_response):
        if raw_response[index] not in "{[":
            index += 1
            continue
        try:
            value, end = decoder.raw_decode(raw_response, index)
        except json.JSONDecodeError:
            index = _bracketed_span_end(raw_response, index)
            continue
        if isinstance(value, dict):
            objects.append(value)
        index = end
    if not objects:
        raise ValueError("response contains no JSON object")
    if len(objects) > 1:
        raise ValueError("response contains more than one JSON object")
    return objects[0]


def _bracketed_span_end(text: str, start: int) -> int:
    """Index just past the bracket that closes the one opened at ``start``.

    Brackets inside double-quoted strings are ignored. Returns ``len(text)``
    when the opening bracket never closes, so no later text is scanned.
    """
    depth = 0
    in_string = False
    index = start
    while index < len(text):
        char = text[index]
        if in_string:
            if char == "\\":
                index += 1
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "{[":
            depth += 1
        elif char in "}]":
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    return len(text)


def parse_quote_visual_verification(raw_response: str) -> str:
    """Parse quote visual verifier response: {"judgment": "..."}."""
    payload = parse_single_json_object(raw_response)
    if not isinstance(payload, dict):
        raise ValueError("quote visual verifier response must be a JSON object")
    judgment = payload.get("judgment")
    valid = {"present_verbatim", "present_paraphrase", "absent"}
    if judgment not in valid:
        raise ValueError(
            "quote visual verifier judgment must be one of "
            + ", ".join(sorted(valid))
        )
    return judgment


# The default runner. Tests replace this seam with an injected fake.
_default_runner: Any = CliTransport()


def _fill_template(base_prompt: str, template_vars: dict[str, Any] | None) -> str:
    if not template_vars:
        return base_prompt
    # Substitute only placeholders from the original template, never from inserted source text.
    return re.sub(r"\{\{(\w+)\}\}", lambda m: str(template_vars.get(m[1], m[0])), base_prompt)


def _compose_prompt(base_prompt: str, inputs: dict[str, Any]) -> str:
    return (
        f"{base_prompt.rstrip()}\n\n"
        "## Machine-readable inputs\n"
        f"{json.dumps(inputs, ensure_ascii=False, indent=2, sort_keys=True)}\n"
    )


def _repair_prompt(
    base_prompt: str,
    inputs: dict[str, Any],
    raw_response: str,
    error: str,
    *,
    repair_format: str = "JSON",
) -> str:
    repair_inputs = {
        "original_inputs": inputs,
        "validation_error": error,
        "previous_response": raw_response,
    }
    return (
        f"{base_prompt.rstrip()}\n\n"
        f"The previous response did not satisfy the {repair_format} contract. "
        f"Return only corrected {repair_format}.\n\n"
        f"{json.dumps(repair_inputs, ensure_ascii=False, indent=2, sort_keys=True)}\n"
    )
