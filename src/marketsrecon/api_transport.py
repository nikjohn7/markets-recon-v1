"""Direct provider API transport, used when a plan freezes ``api`` model access.

Claude steps call the Anthropic Messages API with the key in
``ANTHROPIC_API_KEY``. GPT steps call an OpenAI-compatible chat completions
API with the key in ``OPENAI_API_KEY`` at the plan's frozen base URL, which
covers OpenAI, OpenRouter and other compatible providers. Both use the
official SDKs and sit behind the same runner interface as the CLI transport,
so authorization, call limits, recording, workers and resume are unchanged.

- Keys are read from the environment only when a client is first needed.
  They are never stored on the transport, recorded, or shown in errors:
  provider error text is scrubbed before it is raised or recorded.
- Requests carry content, never file paths. A page route renders the
  requested pages with the reviewed page rendering
  (``page_render.render_page_images``), attaches them as labelled images and
  starts the variable text with the page notice. A whole-document read (Claude
  only) attaches a private, hash-checked copy of the document. Every
  recorded input path the prompt names is rewritten, and an attached file
  must be named.
- Each stage's effort maps to the provider's setting: ``output_config.effort``
  with adaptive thinking for Claude, ``reasoning_effort`` for GPT. Claude
  requests use the CLI's output-token limits for the same route.
- The SDKs' own retries are off. A rate limit (HTTP 429) or transient server
  error (HTTP 5xx) raises ``cli_transport.RateLimited`` with the reported
  delay, so ``llm.call_parsed`` records the attempt and applies its usual
  rate-limit retry, and both attempts count toward the call limit. An
  authentication, payment, permission or unknown-model error stops the
  whole job; any other provider error fails the call. A Claude reply
  that fails mid-stream after HTTP 200 is classified by its error event, so
  an overloaded or rate-limited stream is retried like HTTP 529 or 429.
- A reply must hold one complete text answer by the requested model, with no
  tool use, truncation or refusal. Usage is the provider's reported usage.
  Cost is recorded only when the provider reports it.
"""

from __future__ import annotations

import base64
import email.utils
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from marketsrecon import claude_cache, gpt_cache, page_render
from marketsrecon.gpt_cache import OPENAI_API_URL
from marketsrecon.cli_transport import (
    CODEX_PDF_REFERENCE,
    DEFAULT_RATE_LIMIT_DELAY,
    ProviderOutput,
    RateLimited,
    TransportRequest,
    TransportResult,
    attached_pages,
    page_image_notice,
    request_route,
    screen_request,
)
from marketsrecon.page_render import IMAGE_MAX_PAGES
from marketsrecon.transport_inputs import (
    MARKDOWN_REFERENCE,
    READ_OUTPUT_TOKENS,
    TEXT_OUTPUT_TOKENS,
    AccessStop,
    CallRejected,
    TransportStop,
    claude_size,
    codex_size,
    private_copy,
    recorded_pdf,
    stdin_bytes,
)

ANTHROPIC = "anthropic"
OPENAI_COMPATIBLE = "openai_compatible"
ANTHROPIC_KEY_ENV = "ANTHROPIC_API_KEY"
OPENAI_KEY_ENV = "OPENAI_API_KEY"
OPENAI_BASE_URL_ENV = "OPENAI_BASE_URL"
ANTHROPIC_API_URL = "https://api.anthropic.com"

# The longest a request may wait for data from the provider before it fails as a timeout,
# as the CLI watchdog allows Codex.
REQUEST_TIMEOUT_SECONDS = 1_500
# Claude accepts more images per request than Codex; at most 20 keeps each at full reference size.
CLAUDE_IMAGE_MAX_PAGES = 20
ANTHROPIC_REQUEST_BYTES = 32_000_000
OPENAI_REQUEST_BYTES = 50_000_000
OPENAI_IMAGE_DETAIL = "high"
DOCUMENT_REFERENCE = "the attached document"
# Account, key, model-name and payment problems fail every call alike, so they stop the whole job.
STOP_STATUSES = frozenset({401, 402, 403, 404})
UNKNOWN_MODEL_ERRORS = frozenset({"model_not_found", "model_not_found_error", "unknown_model"})
# A Claude stream can fail after HTTP 200 with an error event; its type names the status it stands for.
STREAM_ERROR_STATUSES = {"rate_limit_error": 429, "api_error": 500, "overloaded_error": 529}
_COMPLETE = {"end_turn", "stop_sequence"}
_TRUNCATED = {"max_tokens", "model_context_window_exceeded"}
_ANSWER_BLOCKS = {"text", "thinking", "redacted_thinking"}
_SNAPSHOT_SUFFIX = re.compile(r"-(?:\d{4}-\d{2}-\d{2}|\d{8})")
_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9._*-]{4,}"),
    re.compile(r"(?i)\bbearer\s+[^\s\"',;]+"),
    re.compile(r"(?i)(x-api-key[\"']?\s*[:=]\s*[\"']?)[^\s\"',;]+"),
)
_TOKEN_NAMES = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


class ApiStop(AccessStop):
    """The provider refused the account, key, payment or model; the whole job stops."""


class ApiCallError(CallRejected):
    """The provider rejected or could not complete one request; the call fails without a retry.

    Its error body is never read for rate-limit wording: only HTTP 429 and 5xx retry.
    """


class ApiTimeout(subprocess.TimeoutExpired, RuntimeError):
    """The provider sent no data for ``REQUEST_TIMEOUT_SECONDS``; recorded as a timeout."""

    def __str__(self) -> str:
        return f"Provider API request received no data for {self.timeout:g} seconds"


def _number(value: Any) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and (not isinstance(value, float) or math.isfinite(value)) and value >= 0)


def _json_escaped(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)[1:-1]


def _forms(path: Path, replacement: str, *, every_form: bool) -> dict[str, str]:
    escaped = _json_escaped(replacement)
    values = (str(path.resolve()), str(path.absolute()), str(path)) if every_form else (str(path),)
    forms: dict[str, str] = {}
    for value in values:
        forms.setdefault(value, replacement)
        forms.setdefault(_json_escaped(value), escaped)
    return forms


def outbound_prompt(request: TransportRequest, attached: Path | None = None, label: str = "") -> str:
    """The prompt with every recorded input path rewritten; ``attached`` must be named.

    The attached file becomes ``label``. Any other recorded input file the
    prompt names becomes its file name, marked as not attached. All forms are
    replaced in one pass, longest first, like ``cli_transport.rewrite_path``.
    """
    prompt = request.dynamic
    forms: dict[str, str] = {}
    if attached is not None:
        forms.update(_forms(Path(attached), label, every_form=True))
        if not any(form in prompt for form in forms):
            raise TransportStop("the request does not name the file the transport would attach")
    for name in request.input_file_hashes:
        path = Path(name)
        for form, replacement in _forms(path, f"{path.name} (a local file that is not attached)",
                                        every_form=False).items():
            forms.setdefault(form, replacement)
    present = sorted((form for form in forms if form in prompt), key=len, reverse=True)
    if not present:
        return prompt
    pattern = re.compile("|".join(re.escape(form) for form in present))
    return pattern.sub(lambda match: forms[match.group(0)], prompt)


def _same_model(reported: Any, requested: str) -> bool:
    """True when the reply names the requested model, allowing a dated snapshot or a vendor prefix."""
    if not isinstance(reported, str) or not reported:
        return False
    for name, wanted in ((reported.lower(), requested.lower()),
                         (reported.lower().rsplit("/", 1)[-1], requested.lower().rsplit("/", 1)[-1])):
        if name == wanted or (name.startswith(wanted) and _SNAPSHOT_SUFFIX.fullmatch(name[len(wanted):])):
            return True
    return False


def _retry_delay(headers: Any) -> int:
    """Seconds to wait from ``retry-after-ms`` or ``retry-after``; at least 1, else the default."""
    try:
        value = headers.get("retry-after-ms") if headers is not None else None
        if value is not None:
            return max(1, math.ceil(float(value) / 1000))
        value = headers.get("retry-after") if headers is not None else None
        if value is not None:
            try:
                return max(1, math.ceil(float(value)))
            except ValueError:
                moment = email.utils.parsedate_to_datetime(value)
                return max(1, math.ceil((moment - datetime.now(timezone.utc)).total_seconds()))
    except (AttributeError, TypeError, ValueError, OverflowError):
        pass
    return DEFAULT_RATE_LIMIT_DELAY


def _dump(value: Any) -> Any:
    dump = getattr(value, "model_dump", None)
    return dump(mode="json") if callable(dump) else value


def _unknown_model_error(body: Any) -> bool:
    """The SDK may unwrap the provider's error object before raising."""
    if not isinstance(body, dict):
        return False
    for detail in (body, body.get("error")):
        if isinstance(detail, dict):
            for field in ("code", "type"):
                value = detail.get(field)
                if isinstance(value, str) and value.lower() in UNKNOWN_MODEL_ERRORS:
                    return True
    return False


class ApiTransport:
    """Shared request handling; subclasses build and read one provider's requests."""

    provider = ""
    engine = ""
    key_env = ""

    def __init__(
        self,
        *,
        base_url: str,
        model_ids: Mapping[str, str] | None = None,
        client: Any = None,
        environ: Mapping[str, str] | None = None,
        scratch_root: Path | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.base_url = base_url
        # Recorded stage -> provider model ID, for stages whose provider names the model differently.
        self.model_ids = dict(model_ids or {})
        self.client = client  # An injected client (tests); otherwise one is built on first use.
        self.environ = environ
        self.scratch_root = scratch_root
        self.sleep = sleep

    def __getstate__(self) -> dict[str, Any]:
        # Worker processes build their own client; an SDK client never crosses a process boundary.
        state = dict(self.__dict__)
        state.pop("_sdk", None)
        return state

    # Keys ---------------------------------------------------------------------

    def _source(self) -> Mapping[str, str]:
        return os.environ if self.environ is None else self.environ

    def _api_key(self) -> str:
        key = (self._source().get(self.key_env) or "").strip()
        if not key:
            raise ApiStop(f"{self.key_env} is not set; API access reads the key from the environment")
        return key

    def redact(self, text: Any) -> str:
        """Text safe to record or raise: the key and anything shaped like a credential are removed."""
        text = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False, default=str)
        key = (self._source().get(self.key_env) or "").strip()
        if key:
            text = text.replace(key, "[redacted]")
        for pattern in _SECRET_PATTERNS:
            text = pattern.sub(lambda match: (match.group(1) if pattern.groups else "") + "[redacted]", text)
        return text

    def _sdk_client(self) -> Any:
        if self.client is not None:
            return self.client
        sdk = self.__dict__.get("_sdk")
        if sdk is None:
            sdk = self._new_client(self._api_key())
            self.__dict__["_sdk"] = sdk
        return sdk

    def _new_client(self, key: str) -> Any:
        raise NotImplementedError

    # Requests -----------------------------------------------------------------

    def model_id(self, request: TransportRequest) -> str:
        return self.model_ids.get(request.stage, request.model)

    def route(self, request: TransportRequest) -> str:
        route = request_route(request)
        return "page_images" if route == "scoped_pdf" else route

    def check_request(self, request: TransportRequest) -> None:
        """Checks that need no files or network; run before a call is reserved."""
        if request.engine != self.engine:
            raise TransportStop(f"the {self.provider} API transport cannot send {request.engine!r} requests")
        if not request.model:
            raise TransportStop(f"{request.engine} transport requires an explicit model")
        route = self.route(request)
        if route == "document_read" and self.engine != "claude":
            raise TransportStop("whole-document reads use the Claude transport")
        screen_request(request, route)
        pages = len(attached_pages(request.visual_pdf)) if route == "page_images" else 0
        prompt_bytes, document = request.text_sizes(route)
        self._size(prompt_bytes, pages, 0, document)

    def _size(self, prompt_bytes: int, pages: int, image_bytes: int, document_bytes: int | None) -> dict[str, int]:
        raise NotImplementedError

    def run_request(self, request: TransportRequest) -> TransportResult:
        self.check_request(request)
        route = self.route(request)
        model_id = self.model_id(request)
        facts: dict[str, Any] = {"mode": "api", "provider": self.provider, "route": route,
                                 "base_url": self.base_url, "model_id": model_id, "prompt_transport": "request_body"}
        scratch = Path(tempfile.mkdtemp(prefix="marketsrecon-call-", dir=self.scratch_root)).resolve()
        try:
            os.chmod(scratch, 0o700)
            images: list[tuple[page_render.RenderedPage, bytes]] = []
            document: Path | None = None
            if route == "page_images":
                visual = request.visual_pdf
                pages = attached_pages(visual)
                facts["requested_pages"] = list(visual.requested_pages)
                facts["render_libraries"] = page_render.library_versions()
                images = self._render(recorded_pdf(visual.pdf_path, scratch, request.input_file_hashes),
                                      pages, scratch)
                facts["attached_pages"] = list(pages)
                facts["images"] = [{"name": image.path.name, "page": image.page, "sha256": image.sha256,
                                    "width": image.width, "height": image.height, "bytes": image.bytes}
                                   for image, _ in images]
                prompt = page_image_notice(pages) + outbound_prompt(request, visual.pdf_path, CODEX_PDF_REFERENCE)
            elif route == "document_read":
                original = Path(request.document_read)
                document = scratch / f"document{original.suffix.lower()}"
                facts["document_sha256"] = private_copy(original, document, request.input_file_hashes)
                prompt = outbound_prompt(request, original, DOCUMENT_REFERENCE)
            elif route == "document_text":
                dynamic = outbound_prompt(request, request.document_read, MARKDOWN_REFERENCE)
                prompt = request.inline_prompt(dynamic, facts)
            else:
                prompt = outbound_prompt(request)
            document_size = document.stat().st_size if document is not None else None
            if route == "document_text":
                document_size = 0
            size = self._size(stdin_bytes(request.reusable + prompt), len(images),
                              sum(image.bytes for image, _ in images), document_size)
            if self.engine == "codex":
                prompt = request.reusable + prompt
            params, settings = self._params(request, route, model_id, prompt, [data for _, data in images], document)
            size["request_bytes"] = len(json.dumps(params, ensure_ascii=False).encode("utf-8"))
            self._check_request_bytes(size["request_bytes"])
            facts.update(request_settings=settings, request_size=size,
                         provider_prompt_sha256=hashlib.sha256(prompt.encode("utf-8")).hexdigest())
            reply = self._send(params, facts)
            stdout = json.dumps(_dump(reply), ensure_ascii=False, sort_keys=True)
            output, error = self._read_reply(reply, model_id, settings, facts)
            completed = subprocess.CompletedProcess(list(request.command), 0, stdout, "")
            return TransportResult(completed, facts, error, output)
        except BaseException as exc:
            # Interrupts keep the facts too, so the attempt record shows what was sent.
            try:
                exc.transport = facts
            except AttributeError:
                pass
            raise
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    def _render(self, pdf: Path, pages: tuple[int, ...], directory: Path) -> list[tuple[page_render.RenderedPage, bytes]]:
        rendered = []
        try:
            for start in range(0, len(pages), IMAGE_MAX_PAGES):
                rendered += page_render.render_page_images(pdf, pages[start:start + IMAGE_MAX_PAGES], directory)
        except page_render.PageRenderError as exc:
            raise CallRejected(str(exc)) from exc
        images = []
        for image in rendered:
            data = image.path.read_bytes()
            if hashlib.sha256(data).hexdigest() != image.sha256:
                raise CallRejected("an attached page image changed before the request")
            images.append((image, data))
        return images

    def _check_request_bytes(self, size: int) -> None:
        raise NotImplementedError

    def _params(self, request, route, model_id, prompt, images, document) -> tuple[dict[str, Any], dict[str, Any]]:
        raise NotImplementedError

    def _send(self, params: dict[str, Any], facts: dict[str, Any]) -> Any:
        """Send one request. A provider failure is raised here, outside the SDK's exception,
        so the raised error never carries the SDK's request, response or headers."""
        reply = self._call(params, facts)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    def _call(self, params: dict[str, Any], facts: dict[str, Any]) -> Any:
        raise NotImplementedError

    def _status_failure(self, status: int, headers: Any, body: Any, message: str, facts: dict[str, Any]) -> BaseException:
        """Classify an error reply. A Claude stream that fails after HTTP 200 is classified by its
        error event's type, and its record keeps the 200 with the event type."""
        facts["http_status"] = status
        stream_error = None
        if 200 <= status < 300:
            detail = body.get("error") if isinstance(body, dict) else None
            stream_error = detail.get("type") if isinstance(detail, dict) else None
            if not isinstance(stream_error, str):
                stream_error = None
            facts["stream_error_type"] = stream_error
            status = STREAM_ERROR_STATUSES.get(stream_error, 0)
            text = self.redact(f"{self.provider} API reported a {stream_error or 'stream'} error during the reply: "
                               f"{message}")
        else:
            text = self.redact(f"{self.provider} API returned HTTP {status}: {message}")
        if status == 429 or status >= 500:
            failure: BaseException = RateLimited(text, _retry_delay(headers))
        elif status in STOP_STATUSES or _unknown_model_error(body):
            failure = ApiStop(text)
        else:
            failure = ApiCallError(text)
        failure.stdout = self.redact(body) if body is not None else ""
        failure.transport = facts
        return failure

    def _transport_failure(self, error: Exception, facts: dict[str, Any], *, timed_out: bool = False) -> BaseException:
        """A timeout, a connection failure or any other SDK error, named by its type only."""
        if timed_out:
            failure: BaseException = ApiTimeout(["api", self.provider], REQUEST_TIMEOUT_SECONDS)
        else:
            failure = ApiCallError(f"the {self.provider} API request failed ({type(error).__name__})")
        failure.transport = facts
        return failure

    def _read_reply(self, reply, model_id, settings, facts) -> tuple[ProviderOutput, str | None]:
        raise NotImplementedError


class AnthropicTransport(ApiTransport):
    """Claude steps through the Anthropic Messages API."""

    provider = ANTHROPIC
    engine = "claude"
    key_env = ANTHROPIC_KEY_ENV

    def __init__(self, *, base_url: str = ANTHROPIC_API_URL, **options: Any):
        super().__init__(base_url=base_url, **options)

    def _new_client(self, key: str) -> Any:
        import anthropic

        return anthropic.Anthropic(api_key=key, base_url=self.base_url, max_retries=0,
                                   timeout=REQUEST_TIMEOUT_SECONDS,
                                   http_client=anthropic.DefaultHttpxClient(follow_redirects=False))

    def _size(self, prompt_bytes, pages, image_bytes, document_bytes):
        if pages > CLAUDE_IMAGE_MAX_PAGES:
            raise CallRejected(f"Claude page images exceed {CLAUDE_IMAGE_MAX_PAGES} pages")
        size = claude_size(prompt_bytes, pages, document_bytes=document_bytes)
        size["image_bytes"] = image_bytes
        return size

    def _check_request_bytes(self, size: int) -> None:
        if size > ANTHROPIC_REQUEST_BYTES:
            raise CallRejected("Claude API request exceeds the provider request size limit")

    def _params(self, request, route, model_id, prompt, images, document):
        content: list[dict[str, Any]] = [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                         "data": base64.standard_b64encode(data).decode("ascii")}}
            for data in images
        ]
        if document is not None:
            if document.suffix == ".pdf":
                source = {"type": "base64", "media_type": "application/pdf",
                          "data": base64.standard_b64encode(document.read_bytes()).decode("ascii")}
            else:
                try:
                    text = (document.read_bytes().decode("utf-8") if request.reusable
                            else document.read_text(encoding="utf-8"))
                    source = {"type": "text", "media_type": "text/plain", "data": text}
                except UnicodeError as exc:
                    raise CallRejected("the document to read is not UTF-8 text or a PDF") from exc
            content.append({"type": "document", "source": source})
        content.append({"type": "text", "text": prompt})
        settings: dict[str, Any] = {
            "max_tokens": TEXT_OUTPUT_TOKENS if route == "text" else READ_OUTPUT_TOKENS,
            "thinking": {"type": "adaptive"},
        }
        if request.effort is not None:
            settings["output_config"] = {"effort": request.effort}
        options, cache = claude_cache.api_options(model_id, request.reusable)
        params = {"model": model_id, "messages": [{"role": "user", "content": content}], **settings, **options}
        return params, {**settings, **cache}

    def _call(self, params, facts):
        import anthropic
        import httpx2

        client = self._sdk_client()
        try:
            # Streaming keeps a long generation within the SDK's request limits.
            with client.messages.stream(**params) as stream:
                message = stream.get_final_message()
        except anthropic.APIStatusError as error:
            facts["request_id"] = getattr(error, "request_id", None)
            return self._status_failure(error.status_code, getattr(error.response, "headers", None),
                                        error.body, error.message, facts)
        except anthropic.APITimeoutError as error:
            return self._transport_failure(error, facts, timed_out=True)
        except (anthropic.AnthropicError, httpx2.HTTPError) as error:
            # Connection failures, invalid replies and stream read errors fail the call.
            return self._transport_failure(error, facts)
        facts["request_id"] = getattr(message, "_request_id", None)
        return message

    def _read_reply(self, message, model_id, settings, facts):
        blocks = list(getattr(message, "content", None) or [])
        kinds = [getattr(block, "type", None) for block in blocks]
        text = "".join(block.text for block in blocks if getattr(block, "type", None) == "text")
        stop = getattr(message, "stop_reason", None)
        raw_usage = _dump(getattr(message, "usage", None))
        output = raw_usage.get("output_tokens") if isinstance(raw_usage, dict) else None
        facts["provider_check"] = {"response_model": getattr(message, "model", None), "stop_reason": stop,
                                   "content_blocks": kinds, "output_tokens": output}
        if stop in _TRUNCATED:
            error = "provider generation was truncated at its output or context limit"
        elif stop == "refusal":
            error = "provider declined the request"
        elif stop not in _COMPLETE or any(kind not in _ANSWER_BLOCKS for kind in kinds):
            error = "provider result lacks a complete generation or used a tool"
        elif not _same_model(getattr(message, "model", None), model_id):
            error = "provider reported a different model"
        elif not text.strip():
            error = "provider returned an empty answer"
        elif output is not None and (type(output) is not int or not 0 <= output <= settings["max_tokens"]):
            error = "provider-reported output tokens exceed the output limit"
        else:
            error = None
        usage = ({name: raw_usage[name] for name in _TOKEN_NAMES if _number(raw_usage.get(name))}
                 if isinstance(raw_usage, dict) else None)
        # The Messages API reports tokens, not cost, so cost stays unknown.
        return ProviderOutput(text, usage or None, raw_usage, None), error


class OpenAICompatibleTransport(ApiTransport):
    """GPT steps through an OpenAI-compatible chat completions API."""

    provider = OPENAI_COMPATIBLE
    engine = "codex"
    key_env = OPENAI_KEY_ENV

    def __init__(self, *, base_url: str = OPENAI_API_URL, **options: Any):
        super().__init__(base_url=base_url, **options)

    def _new_client(self, key: str) -> Any:
        import openai

        client = openai.OpenAI(api_key=key, base_url=self.base_url, max_retries=0, timeout=REQUEST_TIMEOUT_SECONDS,
                               http_client=openai.DefaultHttpxClient(follow_redirects=False))
        if self.base_url != OPENAI_API_URL:
            # The SDK fills these OpenAI account headers from the environment; other providers never get them.
            client.organization = client.project = None
        return client

    def _size(self, prompt_bytes, pages, image_bytes, document_bytes):
        return codex_size(prompt_bytes, pages, image_bytes)

    def _check_request_bytes(self, size: int) -> None:
        if size > OPENAI_REQUEST_BYTES:
            raise CallRejected("GPT API request exceeds the provider request size limit")

    def _params(self, request, route, model_id, prompt, images, document):
        if images:
            content: Any = [{"type": "text", "text": prompt}] + [
                {"type": "image_url", "image_url": {
                    "url": "data:image/png;base64," + base64.standard_b64encode(data).decode("ascii"),
                    "detail": OPENAI_IMAGE_DETAIL}}
                for data in images
            ]
        else:
            content = prompt
        content, settings = gpt_cache.api_options(self.base_url, model_id, request.reusable, content)
        if request.effort is not None:
            settings["reasoning_effort"] = request.effort
        params = {"model": model_id, "messages": [{"role": "user", "content": content}], **settings}
        if images:
            settings["image_detail"] = OPENAI_IMAGE_DETAIL
        return params, settings

    def _call(self, params, facts):
        import httpx2
        import openai

        client = self._sdk_client()
        try:
            completion = client.chat.completions.create(**params)
        except openai.APIStatusError as error:
            facts["request_id"] = getattr(error, "request_id", None)
            return self._status_failure(error.status_code, getattr(error.response, "headers", None),
                                        error.body, error.message, facts)
        except openai.APITimeoutError as error:
            return self._transport_failure(error, facts, timed_out=True)
        except (openai.OpenAIError, httpx2.HTTPError) as error:
            # Connection failures, invalid replies and read errors fail the call.
            return self._transport_failure(error, facts)
        facts["request_id"] = getattr(completion, "_request_id", None)
        return completion

    def _read_reply(self, completion, model_id, settings, facts):
        choices = list(getattr(completion, "choices", None) or [])
        choice = choices[0] if len(choices) == 1 else None
        message = getattr(choice, "message", None)
        finish = getattr(choice, "finish_reason", None)
        text = getattr(message, "content", None)
        raw_usage = _dump(getattr(completion, "usage", None))
        usage, cost = self._usage(raw_usage)
        facts["provider_check"] = {"response_model": getattr(completion, "model", None), "finish_reason": finish,
                                   "choices": len(choices),
                                   "output_tokens": usage.get("output_tokens") if usage else None}
        if choice is None:
            error = "provider did not return exactly one answer"
        elif finish == "length":
            error = "provider generation was truncated at its output or context limit"
        elif finish == "content_filter":
            error = "provider declined the request"
        elif finish != "stop" or getattr(message, "tool_calls", None) or getattr(message, "function_call", None):
            error = "provider result lacks a complete generation or used a tool"
        elif not _same_model(getattr(completion, "model", None), model_id):
            error = "provider reported a different model"
        elif not isinstance(text, str) or not text.strip():
            error = "provider returned an empty answer"
        else:
            error = None
        return ProviderOutput(text if isinstance(text, str) else "", usage, raw_usage, cost), error

    @staticmethod
    def _usage(raw: Any) -> tuple[dict[str, Any] | None, float | None]:
        """Token counts under the recorded names, and the cost when the provider reports one."""
        if not isinstance(raw, dict):
            return None, None
        prompt_details = raw.get("prompt_tokens_details") if isinstance(raw.get("prompt_tokens_details"), dict) else {}
        output_details = (raw.get("completion_tokens_details")
                          if isinstance(raw.get("completion_tokens_details"), dict) else {})
        values = {
            "input_tokens": raw.get("prompt_tokens"),
            "output_tokens": raw.get("completion_tokens"),
            "total_tokens": raw.get("total_tokens"),
            "cached_input_tokens": prompt_details.get("cached_tokens"),
            "reasoning_output_tokens": output_details.get("reasoning_tokens"),
        }
        usage = {name: value for name, value in values.items() if _number(value)}
        # Gateways such as OpenRouter report the request's cost in usage.
        cost = raw.get("cost") if _number(raw.get("cost")) else None
        return usage or None, cost
