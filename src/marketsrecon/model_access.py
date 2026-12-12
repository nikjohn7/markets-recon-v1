"""How a frozen plan reaches each model family.

A plan freezes one access mode for Claude steps (engine ``claude``) and one
for GPT steps (engine ``codex``):

- ``subscription``, the default, runs the reviewed CLI transport
  (``cli_transport.CliTransport``) on the signed-in subscription.
- ``api`` calls the provider API directly (``api_transport``): the Anthropic
  Messages API with ``ANTHROPIC_API_KEY``, or an OpenAI-compatible API with
  ``OPENAI_API_KEY`` at the base URL in ``OPENAI_BASE_URL`` (OpenAI's own
  API when unset).

The families are independent, so Claude can run by subscription while GPT
runs by API. Only a family that at least one plan step uses needs access: a
family no step uses keeps the default and its key is never asked for.
``family_models`` says which models a step of each family may use. In API mode a plan also freezes the GPT base URL and optional
per-stage provider model IDs, because providers such as OpenRouter name
models differently. Optimized requests add a versioned policy to these settings. Baseline
subscription plans omit the model access record.
Keys are read from the environment and never frozen. Changing any of these
settings needs a new plan.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Mapping
from urllib.parse import urlsplit

from marketsrecon.api_transport import (
    ANTHROPIC_KEY_ENV,
    OPENAI_API_URL,
    OPENAI_BASE_URL_ENV,
    OPENAI_KEY_ENV,
    AnthropicTransport,
    OpenAICompatibleTransport,
)
from marketsrecon.cli_transport import CliTransport, TransportRequest, TransportResult, TransportStop
from marketsrecon.llm import CLAUDE_MODELS, CODEX_MODELS
from marketsrecon.recording import jsonable

SUBSCRIPTION = "subscription"
API = "api"
ACCESS_MODES = (SUBSCRIPTION, API)
# Model family -> the engine its steps use.
FAMILY_ENGINES = {"claude": "claude", "gpt": "codex"}
# Engine -> the model family its steps belong to.
ENGINE_FAMILY = {engine: family for family, engine in FAMILY_ENGINES.items()}
FAMILY_NAMES = {"claude": "Claude", "gpt": "GPT"}
_KEYS = {"claude": ANTHROPIC_KEY_ENV, "gpt": OPENAI_KEY_ENV}
_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,199}")
_FIELDS = frozenset({"claude", "gpt", "gpt_base_url", "api_models"})


class ModelAccessError(ValueError):
    """A model access setting or its environment cannot be honored."""


def family_models(family: str, mode: str) -> tuple[str, ...] | None:
    """The models a step of ``family`` may use with access ``mode``.

    Claude steps choose from ``CLAUDE_MODELS`` by subscription or API. GPT
    steps by subscription choose from the Codex CLI's ``CODEX_MODELS``. GPT by
    API returns ``None``, meaning any provider model ID, because
    OpenAI-compatible providers such as OpenRouter name models differently.
    """
    if mode not in ACCESS_MODES:
        raise ModelAccessError(f"Model access must be one of: {', '.join(ACCESS_MODES)}")
    if family == "claude":
        return CLAUDE_MODELS
    if family == "gpt":
        return None if mode == API else CODEX_MODELS
    raise ModelAccessError(f"Unknown model family: {family}")


def check_model(step: str, family: str, mode: str, model: object) -> None:
    """Fail with a plain sentence unless ``model`` suits the step's model family and access mode."""
    valid = family_models(family, mode)
    if valid is not None and model in valid:
        return
    if not isinstance(model, str) or _MODEL_ID.fullmatch(model) is None:
        raise ModelAccessError(f"The {step} step needs a model name of letters, digits and . _ : / @ + - characters.")
    if family == "gpt" and "claude" in model.lower():
        raise ModelAccessError(f"The {step} step uses GPT, but {model} is a Claude model. Choose a GPT model.")
    if family == "claude":
        raise ModelAccessError(
            f"The {step} step uses Claude, but {model} is not a Claude model. Choose one of: {', '.join(valid)}.")
    if valid is not None:
        raise ModelAccessError(
            f"The {step} step uses GPT by subscription, but {model} is not a Codex model. "
            f"Choose one of: {', '.join(valid)}.")


def normalize_base_url(value: str) -> str:
    """An HTTPS base URL without credentials, query or fragment, and no trailing slash."""
    text = value.strip() if isinstance(value, str) else ""
    try:
        parts = urlsplit(text)
    except ValueError:
        parts = None
    if (parts is None or parts.scheme != "https" or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.query or parts.fragment or any(ch.isspace() for ch in text)):
        raise ModelAccessError(f"{OPENAI_BASE_URL_ENV} must be an HTTPS URL without credentials, query or fragment")
    return text.rstrip("/")


@dataclass(frozen=True, slots=True)
class RequestPolicy:
    """Versioned rules bound to the stage models, access routes and engine hashes."""

    mode: str = "optimized"
    layout: str = "instructions-first-compact-v1"
    claude_cli: str = "append-static-exclude-dynamic"
    anthropic: str = "static-ephemeral-5m"
    codex: str = "ephemeral-prefix"
    gpt_api: str = "automatic-or-first-party-key-or-explicit-v1"
    digest: str = "verified-markdown-or-supported-read"


OPTIMIZED = RequestPolicy()
REQUEST_MODES = ("baseline", "optimized")


@dataclass(frozen=True, slots=True)
class ModelAccess:
    claude: str = SUBSCRIPTION
    gpt: str = SUBSCRIPTION
    # Frozen only when GPT steps use the API.
    gpt_base_url: str | None = None
    # (plan stage, provider model ID) pairs in stage order, for API-mode stages only.
    api_models: tuple[tuple[str, str], ...] = ()
    request_policy: RequestPolicy | None = field(default=None, metadata={"record_if_nonempty": True})

    @classmethod
    def from_payload(cls, payload: Any) -> ModelAccess:
        if (not isinstance(payload, dict) or set(payload) - {"request_policy"} != _FIELDS
                or not isinstance(payload["api_models"], list)):
            raise ModelAccessError("Invalid frozen model access")
        policy = None
        if "request_policy" in payload:
            if payload["request_policy"] != jsonable(OPTIMIZED):
                raise ModelAccessError("Unsupported frozen request policy")
            policy = OPTIMIZED
        for entry in payload["api_models"]:
            if not isinstance(entry, list) or len(entry) != 2 or not all(isinstance(item, str) for item in entry):
                raise ModelAccessError("Frozen API model entries must be pairs of stage and model ID strings")
        return cls(payload["claude"], payload["gpt"], payload["gpt_base_url"],
                   tuple((stage, model_id) for stage, model_id in payload["api_models"]), policy)

    @property
    def is_default(self) -> bool:
        return self == ModelAccess()

    def mode(self, engine: str) -> str:
        return self.claude if engine == "claude" else self.gpt

    def verify(self, stage_engines: Mapping[str, str]) -> None:
        """Check the modes, base URL and model IDs against the plan's stages and their engines."""
        if self.request_policy not in (None, OPTIMIZED):
            raise ModelAccessError("Unsupported frozen request policy")
        if self.claude not in ACCESS_MODES or self.gpt not in ACCESS_MODES:
            raise ModelAccessError(f"Model access must be one of: {', '.join(ACCESS_MODES)}")
        if (self.gpt == API) != (self.gpt_base_url is not None):
            raise ModelAccessError("A GPT base URL is frozen exactly when GPT steps use the API")
        if self.gpt_base_url is not None and normalize_base_url(self.gpt_base_url) != self.gpt_base_url:
            raise ModelAccessError("Frozen GPT base URL cannot be honored")
        stages = [entry[0] if isinstance(entry, tuple) and len(entry) == 2 else None for entry in self.api_models]
        order = list(stage_engines)
        if (None in stages or len(set(stages)) != len(stages) or any(stage not in stage_engines for stage in stages)
                or stages != sorted(stages, key=order.index)):
            raise ModelAccessError(f"API model IDs need distinct plan stages: {', '.join(order)}")
        for stage, model_id in self.api_models:
            if self.mode(stage_engines[stage]) != API:
                raise ModelAccessError(f"An API model ID for {stage} needs its model family in API mode")
            if not isinstance(model_id, str) or _MODEL_ID.fullmatch(model_id) is None:
                raise ModelAccessError(f"Invalid API model ID for {stage}")

    def require_environment(self, environ: Mapping[str, str] | None = None) -> None:
        """Fail unless every API-mode family has its key and the GPT base URL matches the plan."""
        source = os.environ if environ is None else environ
        missing = [_KEYS[family] for family in ("claude", "gpt")
                   if getattr(self, family) == API and not (source.get(_KEYS[family]) or "").strip()]
        if missing:
            raise ModelAccessError(
                f"API model access needs {' and '.join(missing)} in the environment; no model call was made",
            )
        current = (source.get(OPENAI_BASE_URL_ENV) or "").strip()
        if self.gpt == API and current and normalize_base_url(current) != self.gpt_base_url:
            raise ModelAccessError(
                f"{OPENAI_BASE_URL_ENV} differs from the plan's frozen GPT base URL; freeze a new plan to change it",
            )

    def describe(self) -> dict[str, Any]:
        return jsonable(self)


def request_settings(access: ModelAccess | None) -> dict | None:
    """Baseline attempts keep their original configuration representation."""
    return access.describe() if access and access.request_policy else None


def choose(
    *, claude: str = SUBSCRIPTION, gpt: str = SUBSCRIPTION, api_models: Mapping[str, str] | None = None,
    environ: Mapping[str, str] | None = None, request_mode: str = "baseline",
) -> ModelAccess:
    """The operator's choices, with the GPT base URL read from the environment for API mode."""
    source = os.environ if environ is None else environ
    base_url = None
    if gpt == API:
        current = (source.get(OPENAI_BASE_URL_ENV) or "").strip()
        base_url = normalize_base_url(current) if current else OPENAI_API_URL
    if api_models is not None and not isinstance(api_models, Mapping):
        raise ModelAccessError("API model IDs must map plan stages to model IDs")
    if request_mode not in REQUEST_MODES:
        raise ModelAccessError("Choose baseline or optimized model requests")
    return ModelAccess(claude, gpt, base_url, tuple((api_models or {}).items()),
                       OPTIMIZED if request_mode == "optimized" else None)


def freeze(
    access: ModelAccess, stage_engines: Mapping[str, str], environ: Mapping[str, str] | None = None,
) -> ModelAccess | None:
    """Verify choices for a new plan. Omit baseline subscription settings.

    A family that no stage uses keeps subscription access, so the plan never
    records API access for it and never asks for its key.
    """
    order = list(stage_engines)
    unknown = [stage for stage, _ in access.api_models if stage not in stage_engines]
    if unknown:
        raise ModelAccessError(f"Unknown plan stage for an API model ID: {unknown[0]}; expected one of {', '.join(order)}")
    used = {ENGINE_FAMILY.get(engine) for engine in stage_engines.values()}
    ordered = ModelAccess(access.claude if "claude" in used else SUBSCRIPTION,
                          access.gpt if "gpt" in used else SUBSCRIPTION,
                          access.gpt_base_url if "gpt" in used else None,
                          tuple(sorted(access.api_models, key=lambda entry: order.index(entry[0]))), access.request_policy)
    ordered.verify(stage_engines)
    ordered.require_environment(environ)
    return None if ordered.is_default else ordered


class ModelAccessRunner:
    """Send each request through the transport its model family's frozen access mode names."""

    def __init__(
        self, access: ModelAccess, model_ids: Mapping[str, str] | None = None, *,
        cli: Any = None, claude_api: Any = None, gpt_api: Any = None,
    ):
        cli = cli if cli is not None else CliTransport()
        ids = dict(model_ids or {})
        self.access = access
        self.transports = {
            "claude": cli if access.claude == SUBSCRIPTION else (
                claude_api if claude_api is not None else AnthropicTransport(model_ids=ids)),
            "codex": cli if access.gpt == SUBSCRIPTION else (
                gpt_api if gpt_api is not None else OpenAICompatibleTransport(base_url=access.gpt_base_url,
                                                                              model_ids=ids)),
        }
        self.sleep = getattr(cli, "sleep", time.sleep)

    def _transport(self, request: TransportRequest) -> Any:
        transport = self.transports.get(request.engine)
        if transport is None:
            raise TransportStop(f"no model transport for engine {request.engine!r}")
        return transport

    def check_request(self, request: TransportRequest) -> None:
        self._transport(request).check_request(request)

    def run_request(self, request: TransportRequest) -> TransportResult:
        return self._transport(request).run_request(request)


def runner_for(access: ModelAccess | None, record_stages: Mapping[str, str]) -> ModelAccessRunner | None:
    """The runner for a frozen plan; ``None`` keeps the engine's default CLI transport.

    ``record_stages`` maps each plan stage to the stage its model calls record.
    """
    if access is None:
        return None
    return ModelAccessRunner(access, {record_stages[stage]: model_id for stage, model_id in access.api_models})
