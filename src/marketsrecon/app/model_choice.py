"""Per-step model choices for a new batch or summary plan.

The operator keeps the production profile, or chooses for each step a model
family, a model and an effort. A step's model list holds only its family's
models for that family's access mode (`model_access.family_models`); GPT by
API takes any provider model ID as text. A changed family resets the step's
model, so a model of the other family is never carried over. The service
checks every model again when the plan is frozen.

Form fields, per step stage `S` (for example `analyze` or `digest`):

    model_profile     "production" or "custom"
    family_S          "claude" or "gpt"
    model_S           a model name or, for GPT by API, a provider model ID
    effort_S          one of the step engine's efforts
    shown_family_S    the family the page showed, so a changed family is seen
    all_family        "claude" or "gpt": set every step to that family
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from marketsrecon.batch_plan import (
    RECONCILE_STAGE, STEP_NAMES, ModelSettings, default_extraction_settings, default_model_settings,
)
from marketsrecon.llm import CODEX_MODELS, ENGINE_CONFIGS
from marketsrecon.model_access import (
    API, ENGINE_FAMILY, FAMILY_ENGINES, FAMILY_NAMES, SUBSCRIPTION, ModelAccessError, check_model, family_models,
)
from marketsrecon.summary_plan import STEP_NAMES as SUMMARY_STEP_NAMES
from marketsrecon.summary_plan import default_digest_settings, default_firm_page_settings

from marketsrecon.app.errors import invalid

PRODUCTION, CUSTOM = "production", "custom"
PROFILES = (PRODUCTION, CUSTOM)
# The model a step gets when it moves to a family its production setting does not use.
FAMILY_DEFAULTS = {"claude": "claude-opus-5-5", "gpt": "gpt-6.2-sol"}
DEFAULT_EFFORT = "high"
GROUPER = "grouper"
# Batch steps in page order; group resolution follows when the batch has group notes.
BATCH_STEPS = ("analyze", "checker", "arbiter", "quote_visual", "evidence", RECONCILE_STAGE)
SUMMARY_STEPS = ("digest", "firm_page")
NAMES = {**STEP_NAMES, **SUMMARY_STEP_NAMES}
DIFFERS = "Differs from the production profile; results may differ from earlier batches."


def production_settings(stage: str) -> ModelSettings:
    """The production profile's settings for one step."""
    if stage == "digest":
        return default_digest_settings()
    if stage == "firm_page":
        return default_firm_page_settings()
    return default_model_settings(stage)


def as_choice(settings: ModelSettings) -> dict:
    return {"family": ENGINE_FAMILY[settings.engine], "model": settings.model, "effort": settings.effort}


def label(stage: str) -> str:
    name = NAMES.get(stage, stage)
    return name[:1].upper() + name[1:]


def step_mode(stage: str, family: str, modes: Mapping[str, str]) -> str:
    """The access mode a step's model is chosen for; group resolution always uses the subscription CLIs."""
    return SUBSCRIPTION if stage == GROUPER else modes.get(family, SUBSCRIPTION)


def family_choice(stage: str, family: str, effort: str | None) -> dict:
    """A step moved to `family`: its production model when production uses that family, else the
    family default; the effort is kept when the family's engine accepts it, else high."""
    production = production_settings(stage)
    engine = FAMILY_ENGINES[family]
    model = production.model if production.engine == engine else FAMILY_DEFAULTS[family]
    return {"family": family, "model": model,
            "effort": effort if effort in ENGINE_CONFIGS[engine].efforts else DEFAULT_EFFORT}


def _text(form, key: str) -> str:
    value = form.get(key)
    return value.strip() if isinstance(value, str) else ""


def read_profile(form, current: str = PRODUCTION) -> str:
    """The submitted profile; a shortcut button chooses custom."""
    if _text(form, "all_family"):
        return CUSTOM
    profile = _text(form, "model_profile") or current
    if profile not in PROFILES:
        raise invalid("Choose Production profile or Custom.")
    return profile


def read_steps(form, stages, saved: Mapping[str, dict], modes: Mapping[str, str], *, refresh: bool) -> dict:
    """Step choices from the form; a step the form leaves out keeps its saved choice.

    A changed family resets the step's model (see `family_choice`). With
    `refresh` (Update models), a model or effort that no longer suits its
    family and access mode is reset the same way; otherwise it is kept as
    submitted for the service to check when the plan is built.
    """
    shortcut = _text(form, "all_family")
    if shortcut and shortcut not in FAMILY_ENGINES:
        raise invalid("Choose Claude or GPT.")
    steps = {}
    for stage in stages:
        before = saved.get(stage) or as_choice(production_settings(stage))
        shown = _text(form, f"shown_family_{stage}") or before["family"]
        family = shortcut or _text(form, f"family_{stage}") or before["family"]
        if family not in FAMILY_ENGINES:
            raise invalid(f"Choose Claude or GPT for the {NAMES.get(stage, stage)} step.")
        model = _text(form, f"model_{stage}") or before["model"]
        effort = _text(form, f"effort_{stage}") or before["effort"]
        if family != shown:
            steps[stage] = family_choice(stage, family, effort)
            continue
        choice = {"family": family, "model": model, "effort": effort}
        if refresh:
            reset = family_choice(stage, family, effort)
            try:
                check_model(NAMES.get(stage, stage), family, step_mode(stage, family, modes), model)
            except ModelAccessError:
                choice["model"] = reset["model"]
            choice["effort"] = reset["effort"]
        steps[stage] = choice
    return steps


def stage_settings(stage: str, choice: Mapping[str, str], mode: str, title: str) -> tuple[ModelSettings, str | None]:
    """The frozen settings of one chosen step and its provider model ID, if any.

    Refuses, under `title`, a model that does not suit the step's family and
    access mode. For GPT by API, a provider model ID that is not a Codex model
    name is sent as the step's API model ID, and the frozen engine model stays
    a Codex model.
    """
    step = NAMES.get(stage, stage)
    family, model, effort = choice.get("family"), choice.get("model"), choice.get("effort")
    if family not in FAMILY_ENGINES:
        raise invalid(f"Choose Claude or GPT for the {step} step.", title)
    engine = FAMILY_ENGINES[family]
    try:
        check_model(step, family, mode, model)
    except ModelAccessError as exc:
        raise invalid(str(exc), title) from None
    efforts = ENGINE_CONFIGS[engine].efforts
    if effort not in efforts:
        raise invalid(f"Choose an effort for the {step} step: {', '.join(efforts)}.", title)
    if family == "gpt" and mode == API and model not in CODEX_MODELS:
        return ModelSettings(engine, FAMILY_DEFAULTS["gpt"], effort), model
    return ModelSettings(engine, model, effort), None


def chosen_settings(
    steps: Mapping[str, dict], stages, modes: Mapping[str, str], title: str,
) -> tuple[dict[str, ModelSettings], dict[str, str]]:
    """(stage -> frozen settings, stage -> provider model ID) for the chosen steps."""
    settings, api_models = {}, {}
    for stage in stages:
        choice = steps.get(stage) or as_choice(production_settings(stage))
        frozen, api_model = stage_settings(stage, choice, step_mode(stage, choice.get("family"), modes), title)
        settings[stage] = frozen
        if api_model is not None:
            api_models[stage] = api_model
    return settings, api_models


def batch_models(record: dict) -> dict:
    """The draft's saved model choices: {"profile", "steps"}; older records keep the production profile."""
    models = record.get("models") or {}
    profile = models.get("profile") if models.get("profile") in PROFILES else PRODUCTION
    steps = models.get("steps") if isinstance(models.get("steps"), dict) else {}
    return {"profile": profile, "steps": steps}


def grouper_settings(record: dict) -> ModelSettings | None:
    """The custom group resolution settings of a draft; None for the production profile."""
    models = batch_models(record)
    if models["profile"] != CUSTOM or GROUPER not in models["steps"]:
        return None
    settings, _ = chosen_settings(models["steps"], (GROUPER,), {}, "Group notes refused.")
    return settings[GROUPER]


def effective_grouper(record: dict) -> ModelSettings:
    """The settings the next grouping request of a draft uses."""
    try:
        chosen = grouper_settings(record)
    except Exception:
        chosen = None
    return chosen if chosen is not None else production_settings(GROUPER)


def grouping_line(settings: ModelSettings) -> str:
    family = ENGINE_FAMILY.get(settings.engine, "gpt")
    cli = "Claude CLI" if family == "claude" else "Codex CLI"
    return (f"Resolving group notes makes 1 {FAMILY_NAMES[family]} call through the signed-in {cli} "
            "(subscription), whatever the batch's model access.")


# --------------------------------------------------------------------------- #
# Display
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class StepRow:
    stage: str
    label: str
    family: str
    model: str
    effort: str
    # The family's models for the access mode; None means any provider model ID (GPT by API).
    models: tuple[str, ...] | None
    efforts: tuple[str, ...]

    @property
    def family_name(self) -> str:
        return FAMILY_NAMES.get(self.family, self.family)


@dataclass(frozen=True)
class ModelChoice:
    """Everything the Models card shows."""

    profile: str
    rows: tuple[StepRow, ...]
    production: tuple[StepRow, ...]
    # Families at least one step uses, in Claude, GPT order; their access choices show.
    families: tuple[str, ...]
    differs: bool

    @property
    def custom(self) -> bool:
        return self.profile == CUSTOM


def _row(stage: str, choice: Mapping[str, str], modes: Mapping[str, str]) -> StepRow:
    family = choice["family"]
    return StepRow(stage, label(stage), family, choice["model"], choice["effort"],
                   family_models(family, step_mode(stage, family, modes)),
                   ENGINE_CONFIGS[FAMILY_ENGINES[family]].efforts)


def model_choice(profile: str, steps: Mapping[str, dict], stages, modes: Mapping[str, str]) -> ModelChoice:
    """The Models card for `stages`; `steps` holds the custom choices, missing steps use production."""
    production = {stage: as_choice(production_settings(stage)) for stage in stages}
    chosen = {stage: steps.get(stage) or production[stage] for stage in stages} if profile == CUSTOM else production
    rows = tuple(_row(stage, chosen[stage], modes) for stage in stages)
    used = {chosen[stage]["family"] for stage in stages if stage != GROUPER}
    return ModelChoice(
        profile, rows, tuple(_row(stage, production[stage], modes) for stage in stages),
        tuple(family for family in FAMILY_ENGINES if family in used),
        profile == CUSTOM and any(chosen[stage] != production[stage] for stage in stages),
    )


def batch_differs(frozen, grouper: ModelSettings | None = None) -> bool:
    """Whether a frozen batch plan's step settings or API model IDs differ from the production profile."""
    production = default_extraction_settings()
    if any(getattr(frozen.settings, stage) != getattr(production, stage) for stage in BATCH_STEPS):
        return True
    if frozen.model_access is not None and frozen.model_access.api_models:
        return True
    return grouper is not None and grouper != production_settings(GROUPER)


def summary_differs(frozen) -> bool:
    """Whether a frozen summary plan's step settings or API model IDs differ from the production profile."""
    if frozen.settings.digest != default_digest_settings():
        return True
    if frozen.settings.firm_page is not None and frozen.settings.firm_page != default_firm_page_settings():
        return True
    return frozen.model_access is not None and bool(frozen.model_access.api_models)


def plan_families(stage_engines: Mapping[str, str]) -> tuple[str, ...]:
    """The families a frozen plan's steps use, in Claude, GPT order."""
    used = {ENGINE_FAMILY.get(engine) for engine in stage_engines.values()}
    return tuple(family for family in FAMILY_ENGINES if family in used)
