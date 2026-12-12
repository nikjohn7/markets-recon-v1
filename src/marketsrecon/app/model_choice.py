"""Per-step model choices for a new batch or summary.

Every step has a model family, a model and an effort. The table starts with
the recommended settings (the production profile) and can be changed row by
row, or all at once with Recommended settings, All Claude or All GPT. A
step's model list holds only its family's models for that family's access
mode (`model_access.family_models`). GPT by API also accepts any provider
model ID, typed after choosing "Other". A changed family resets the step's
model, so a model of the other family is never carried over. The service
checks every model again when the plan is frozen.

The page applies the buttons and family changes in place (app.js) from the
data `client_data` returns. Without JavaScript the buttons submit and the
server applies them the same way (`read_steps`).

Form fields, per step stage `S` (for example `analyze` or `digest`):

    family_S          "claude" or "gpt"
    model_S           a model name, or OTHER for a typed GPT provider model ID
    model_other_S     the typed provider model ID when model_S is OTHER
    effort_S          one of the step engine's efforts
    shown_family_S    the family the page showed, so a changed family is seen
    preset            "recommended", "claude" or "gpt": set every step at once
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass

from marketsrecon.batch_plan import (
    RECONCILE_STAGE, STEP_NAMES, ModelSettings, default_extraction_settings, default_model_settings,
)
from marketsrecon.llm import CLAUDE_MODELS, CODEX_MODELS, ENGINE_CONFIGS
from marketsrecon.model_access import (
    API, ENGINE_FAMILY, FAMILY_ENGINES, FAMILY_NAMES, SUBSCRIPTION, ModelAccessError, check_model, family_models,
)
from marketsrecon.summary_plan import STEP_NAMES as SUMMARY_STEP_NAMES
from marketsrecon.summary_plan import default_digest_settings, default_firm_page_settings

from marketsrecon.app.errors import invalid

RECOMMENDED = "recommended"
PRESETS = (RECOMMENDED, "claude", "gpt")
OTHER = "__other__"
# The model a step gets when it moves to a family its recommended setting does not use.
FAMILY_DEFAULTS = {"claude": "claude-opus-5-5", "gpt": "gpt-6.2-sol"}
DEFAULT_EFFORT = "high"
GROUPER = "grouper"
# Batch steps in page order; grouping follows when the batch has group notes.
BATCH_STEPS = ("analyze", "checker", "arbiter", "quote_visual", "evidence", RECONCILE_STAGE)
SUMMARY_STEPS = ("digest", "firm_page")
NAMES = {**STEP_NAMES, **SUMMARY_STEP_NAMES}
DIFFERS = "Differs from the recommended settings; results may differ from earlier batches."
EFFORT_LABELS = {"low": "Low", "medium": "Medium", "high": "High", "xhigh": "Extra high", "max": "Maximum"}

# Stage -> (plain name, what it does, why the recommended model).
STEP_INFO = {
    "analyze": ("Find views", "Reads each document and lists the investment views it states.",
                "It does most of the work, so it keeps the setting the reviewed results were produced with."),
    "checker": ("Check", "A second model re-reads each finding against the document.",
                "A different model family from Find views, so the check is an independent second opinion."),
    "arbiter": ("Settle conflicts", "Runs only when findings on the same asset class collide, and picks the one "
                "the document supports best.", "Matches the settings used for the reviewed results."),
    "quote_visual": ("Check pages", "Looks at PDF page images to confirm quotes and views shown in charts or "
                     "tables.", "Each request covers a single page, so a fast model is enough."),
    "evidence": ("Confirm evidence", "When several findings cite the same passage, keeps the ones it supports "
                 "best.", "Matches the settings used for the reviewed results."),
    RECONCILE_STAGE: ("Combine similar views", "Decides whether views from different documents on closely "
                      "related asset classes are the same view.",
                      "It judges small groups of views, so medium effort is enough."),
    GROUPER: ("Group documents", "Reads your group notes once and works out which documents belong together.",
              "Always runs through the subscription app on this computer, whatever access is chosen."),
    "digest": ("Document summaries", "Writes a short summary of each document from its checked results.",
               "Matches the settings used for earlier summaries."),
    "firm_page": ("Firm summaries", "Writes one page per firm from its document summaries.",
                  "Matches the settings used for earlier summaries."),
}


def production_settings(stage: str) -> ModelSettings:
    """The recommended (production profile) settings for one step."""
    if stage == "digest":
        return default_digest_settings()
    if stage == "firm_page":
        return default_firm_page_settings()
    return default_model_settings(stage)


def as_choice(settings: ModelSettings) -> dict:
    return {"family": ENGINE_FAMILY[settings.engine], "model": settings.model, "effort": settings.effort}


def recommended(stages) -> dict[str, dict]:
    return {stage: as_choice(production_settings(stage)) for stage in stages}


def model_label(model: str) -> str:
    """"Claude Opus 5.5", "GPT-6.2 Sol" or "GPT-5.5"; other names as written."""
    claude = re.fullmatch(r"claude-([a-z]+)-(\d+)-(\d+)", model or "")
    if claude:
        return f"Claude {claude.group(1).capitalize()} {claude.group(2)}.{claude.group(3)}"
    gpt = re.fullmatch(r"gpt-([\d.]+)(?:-([a-z]+))?", model or "")
    if gpt:
        return f"GPT-{gpt.group(1)}" + (f" {gpt.group(2).capitalize()}" if gpt.group(2) else "")
    return model


def effort_label(effort: str) -> str:
    return EFFORT_LABELS.get(effort, effort)


def label(stage: str) -> str:
    """The step's plain name."""
    return STEP_INFO[stage][0] if stage in STEP_INFO else NAMES.get(stage, stage).capitalize()


def step_mode(stage: str, family: str, modes: Mapping[str, str]) -> str:
    """The access mode a step's model is chosen for; grouping always uses the subscription CLIs."""
    return SUBSCRIPTION if stage == GROUPER else modes.get(family, SUBSCRIPTION)


def family_choice(stage: str, family: str, effort: str | None) -> dict:
    """A step moved to `family`: its recommended model when that uses the family, else the family
    default; the effort is kept when the family's engine accepts it, else the recommended or high."""
    production = production_settings(stage)
    engine = FAMILY_ENGINES[family]
    same = production.engine == engine
    model = production.model if same else FAMILY_DEFAULTS[family]
    efforts = ENGINE_CONFIGS[engine].efforts
    fallback = production.effort if same else DEFAULT_EFFORT
    return {"family": family, "model": model, "effort": effort if effort in efforts else fallback}


def preset_steps(preset: str, stages) -> dict[str, dict]:
    """Every step set by one of the three buttons."""
    if preset == RECOMMENDED:
        return recommended(stages)
    if preset not in FAMILY_ENGINES:
        raise invalid("Choose Recommended settings, All Claude or All GPT.")
    return {stage: family_choice(stage, preset, production_settings(stage).effort) for stage in stages}


def _text(form, key: str) -> str:
    value = form.get(key)
    return value.strip() if isinstance(value, str) else ""


def read_steps(form, stages, saved: Mapping[str, dict], modes: Mapping[str, str]) -> dict:
    """Step choices from the form; a step the form leaves out keeps its saved choice.

    A `preset` sets every step. A changed family resets the step's model (see
    `family_choice`), and so does a model that does not suit the family's
    access mode, such as a typed model ID after GPT moves to subscription.
    Otherwise a typed GPT provider model ID is kept for the service to check.
    """
    preset = _text(form, "preset")
    if preset:
        return preset_steps(preset, stages)
    steps = {}
    for stage in stages:
        before = saved.get(stage) or as_choice(production_settings(stage))
        shown = _text(form, f"shown_family_{stage}") or before["family"]
        family = _text(form, f"family_{stage}") or before["family"]
        if family not in FAMILY_ENGINES:
            raise invalid(f"Choose Claude or GPT for the {label(stage)} step.")
        model = _text(form, f"model_{stage}") or before["model"]
        if model == OTHER:
            model = _text(form, f"model_other_{stage}")
            if not model:
                raise invalid(f"Type a model name for the {label(stage)} step, or choose one from the list.")
        effort = _text(form, f"effort_{stage}") or before["effort"]
        if family != shown:
            steps[stage] = family_choice(stage, family, effort)
            continue
        choice = {"family": family, "model": model, "effort": effort}
        listed = family_models(family, step_mode(stage, family, modes))
        if listed is not None and model not in listed:
            choice["model"] = family_choice(stage, family, effort)["model"]
        if effort not in ENGINE_CONFIGS[FAMILY_ENGINES[family]].efforts:
            choice["effort"] = family_choice(stage, family, effort)["effort"]
        steps[stage] = choice
    return steps


def stage_settings(stage: str, choice: Mapping[str, str], mode: str, title: str) -> tuple[ModelSettings, str | None]:
    """The frozen settings of one chosen step and its provider model ID, if any.

    Refuses, under `title`, a model that does not suit the step's family and
    access mode. For GPT by API, a provider model ID that is not a Codex model
    name is sent as the step's API model ID, and the frozen engine model stays
    a Codex model.
    """
    step = label(stage)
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


def differs(steps: Mapping[str, dict], stages) -> bool:
    """Whether any of `stages` differs from the recommended settings."""
    production = recommended(stages)
    return any((steps.get(stage) or production[stage]) != production[stage] for stage in stages)


def batch_models(record: dict) -> dict:
    """The draft's saved model choices: {"steps"}; an older record's production profile keeps no steps."""
    models = record.get("models") or {}
    steps = models.get("steps") if isinstance(models.get("steps"), dict) else {}
    if models.get("profile") == "production":
        steps = {}
    return {"steps": steps}


def grouper_settings(record: dict) -> ModelSettings | None:
    """The chosen grouping settings of a draft; None when they are the recommended ones."""
    steps = batch_models(record)["steps"]
    if GROUPER not in steps or not differs(steps, (GROUPER,)):
        return None
    settings, _ = chosen_settings(steps, (GROUPER,), {}, "Group notes refused.")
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
    return (f"Grouping makes one {FAMILY_NAMES[family]} request through the {FAMILY_NAMES[family]} subscription app "
            "on this computer, whatever access you choose below.")


# --------------------------------------------------------------------------- #
# Display
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class StepRow:
    stage: str
    label: str
    does: str
    why: str
    recommended: str
    family: str
    model: str
    effort: str
    # (value, label) pairs the model list offers for the family and access mode.
    models: tuple[tuple[str, str], ...]
    # True when the list ends with "Other (type a model name)" (GPT by API).
    other: bool
    efforts: tuple[tuple[str, str], ...]

    @property
    def family_name(self) -> str:
        return FAMILY_NAMES.get(self.family, self.family)

    @property
    def custom(self) -> bool:
        """A typed provider model ID that is not in the list."""
        return self.other and self.model not in {value for value, _ in self.models}

    @property
    def model_label(self) -> str:
        return model_label(self.model)

    @property
    def effort_label(self) -> str:
        return effort_label(self.effort)


@dataclass(frozen=True)
class ModelChoice:
    """Everything the models table shows."""

    rows: tuple[StepRow, ...]
    # Families at least one step uses, in Claude, GPT order; their access choices show.
    families: tuple[str, ...]
    differs: bool
    # JSON for the page script: lists, presets and families (see `client_data`).
    data: str


def _options(family: str, mode: str) -> tuple[tuple[tuple[str, str], ...], bool]:
    listed = family_models(family, mode)
    names = listed if listed is not None else (CLAUDE_MODELS if family == "claude" else CODEX_MODELS)
    return tuple((name, model_label(name)) for name in names), listed is None


def recommended_text(stage: str) -> str:
    settings = production_settings(stage)
    return f"{model_label(settings.model)}, {effort_label(settings.effort).lower()} effort"


def _row(stage: str, choice: Mapping[str, str], modes: Mapping[str, str]) -> StepRow:
    family = choice["family"]
    models, other = _options(family, step_mode(stage, family, modes))
    name, does, why = STEP_INFO.get(stage, (label(stage), "", ""))
    efforts = ENGINE_CONFIGS[FAMILY_ENGINES[family]].efforts
    return StepRow(stage, name, does, why, recommended_text(stage), family, choice["model"], choice["effort"],
                   models, other, tuple((effort, effort_label(effort)) for effort in efforts))


def client_data(stages, modes: Mapping[str, str]) -> str:
    """The lists and presets the page script needs to change the table in place."""
    lists = {
        family: {mode: [list(item) for item in _options(family, mode)[0]] for mode in (SUBSCRIPTION, API)}
        for family in FAMILY_ENGINES
    }
    return json.dumps({
        "lists": lists,
        "efforts": {family: [[effort, effort_label(effort)] for effort in ENGINE_CONFIGS[engine].efforts]
                    for family, engine in FAMILY_ENGINES.items()},
        "presets": {preset: preset_steps(preset, stages) for preset in PRESETS},
        "families": {stage: {family: family_choice(stage, family, None) for family in FAMILY_ENGINES}
                     for stage in stages},
        "subscription_only": [stage for stage in stages if stage == GROUPER],
        "other": OTHER,
    }, separators=(",", ":"))


def model_choice(steps: Mapping[str, dict], stages, modes: Mapping[str, str]) -> ModelChoice:
    """The models table for `stages`; missing steps use the recommended settings."""
    production = recommended(stages)
    chosen = {stage: steps.get(stage) or production[stage] for stage in stages}
    rows = tuple(_row(stage, chosen[stage], modes) for stage in stages)
    used = {chosen[stage]["family"] for stage in stages if stage != GROUPER}
    return ModelChoice(
        rows, tuple(family for family in FAMILY_ENGINES if family in used),
        any(chosen[stage] != production[stage] for stage in stages), client_data(stages, modes),
    )


def batch_differs(frozen, grouper: ModelSettings | None = None) -> bool:
    """Whether a frozen batch plan's step settings or API model IDs differ from the recommended settings."""
    production = default_extraction_settings()
    if any(getattr(frozen.settings, stage) != getattr(production, stage) for stage in BATCH_STEPS):
        return True
    if frozen.model_access is not None and frozen.model_access.api_models:
        return True
    return grouper is not None and grouper != production_settings(GROUPER)


def summary_differs(frozen) -> bool:
    """Whether a frozen summary plan's step settings or API model IDs differ from the recommended settings."""
    if frozen.settings.digest != default_digest_settings():
        return True
    if frozen.settings.firm_page is not None and frozen.settings.firm_page != default_firm_page_settings():
        return True
    return frozen.model_access is not None and bool(frozen.model_access.api_models)


def plan_families(stage_engines: Mapping[str, str]) -> tuple[str, ...]:
    """The families a frozen plan's steps use, in Claude, GPT order."""
    used = {ENGINE_FAMILY.get(engine) for engine in stage_engines.values()}
    return tuple(family for family in FAMILY_ENGINES if family in used)
