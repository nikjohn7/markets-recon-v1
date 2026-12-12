"""Owner approvals and durable call reservations for the batch service."""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Self

from marketsrecon import llm, provenance, reconcile, run, sharedevidence
from marketsrecon.batch_plan import RECONCILE_STAGE, BatchError, BatchPlan, ModelSettings
from marketsrecon.batch_store import AttemptRecord, JobStore, JobWriter
from marketsrecon.model_access import ModelAccess, request_settings
from marketsrecon.recording import (
    SCHEMA_VERSION,
    AttemptCompletion,
    AttemptReservation,
    RecordingContext,
    RecordingError,
    content_hash,
    jsonable,
)
from marketsrecon.resources import PACKAGE_ROOT
from marketsrecon.status_records import dashboard_active, read_status_file


_BATCH_AUTHORIZATION = "authorization.json"
_WATERMARK = "call-watermark.json"
_OUTCOMES = frozenset({
    "success", "parse_error", "parser_error", "engine_error", "runner_error", "timeout", "recording_error",
    "interrupted", "rate_limited",
})
# Reconciliation dispatches only its near-leaf judgments; every other model
# stage belongs to a source processing unit.
NEARLEAF_STAGE = "reconcile_nearleaf"
_BATCH_ATTEMPT_STAGES = frozenset({"unit", RECONCILE_STAGE})


class DispatchError(BatchError, RecordingError):
    """A required approval, dispatch setting or call record is invalid."""


def _hex_id(value: object, digits: int) -> bool:
    return isinstance(value, str) and re.fullmatch(f"[0-9a-f]{{{digits}}}", value) is not None


def _strict_object(pairs: list[tuple[str, object]]) -> dict:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate JSON fields")
    return value


@dataclass(frozen=True, slots=True)
class _Authorization:
    job_id: str

    @classmethod
    def from_payload(cls, payload: dict) -> Self:
        try:
            approval = cls(**payload)
        except TypeError as exc:
            raise DispatchError("Invalid owner authorization fields") from exc
        approval.verify()
        return approval

    @classmethod
    def load(cls, path: str | Path) -> Self:
        try:
            payload = json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=_strict_object)
        except (OSError, ValueError) as exc:
            raise DispatchError("Cannot read owner authorization") from exc
        return cls.from_payload(payload)

    def verify(self) -> None:
        if not _hex_id(self.job_id, 32):
            raise DispatchError("Invalid authorization job ID")


@dataclass(frozen=True, slots=True)
class BatchAuthorization(_Authorization):
    plan_sha256: str
    call_limit: int

    def verify(self) -> None:
        _Authorization.verify(self)
        if not _hex_id(self.plan_sha256, 64):
            raise DispatchError("Invalid authorization plan hash")
        if type(self.call_limit) is not int or self.call_limit < 0:
            raise DispatchError("The authorization call limit must be a non-negative integer")


@dataclass(frozen=True, slots=True)
class GroupingAuthorization(_Authorization):
    request_sha256: str
    call_limit: int = 1

    def verify(self) -> None:
        _Authorization.verify(self)
        if not _hex_id(self.request_sha256, 64):
            raise DispatchError("Invalid authorization grouping request hash")
        if type(self.call_limit) is not int or self.call_limit != 1:
            raise DispatchError("The grouping authorization call limit must be one")


def _archive_path(approval: BatchAuthorization | GroupingAuthorization) -> str:
    if isinstance(approval, GroupingAuthorization):
        return f"authorizations/grouping-{approval.request_sha256}.json"
    return f"authorizations/batch-{content_hash(approval)}.json"


def read_batch_authorization(store: JobStore) -> BatchAuthorization | None:
    payload = store.read_record(_BATCH_AUTHORIZATION, missing_ok=True)
    if payload is None:
        return None
    approval = BatchAuthorization.from_payload(payload)
    plan = store.read_plan()
    if (approval.job_id != plan.job_id or approval.plan_sha256 != plan.sha256
            or store.read_record(_archive_path(approval)) != payload):
        raise DispatchError("Recorded batch authorization does not match this job and frozen plan")
    return approval


def read_grouping_authorization(store: JobStore, request_sha256: str) -> GroupingAuthorization | None:
    if not _hex_id(request_sha256, 64):
        raise DispatchError("Invalid grouping request hash")
    payload = store.read_record(f"authorizations/grouping-{request_sha256}.json", missing_ok=True)
    if payload is None:
        return None
    approval = GroupingAuthorization.from_payload(payload)
    if approval.job_id != store.read_state().job_id or approval.request_sha256 != request_sha256:
        raise DispatchError("Recorded grouping authorization does not match this job and request")
    return approval


@dataclass(frozen=True, slots=True)
class CallRecord:
    sequence: int
    attempt_id: str
    scope: str
    binding_sha256: str
    authorization_sha256: str
    stage: str
    engine: str
    model: str
    effort: str
    call_id: str
    model_attempt: int
    record_dir: str
    started_at: str
    status: str = "reserved"
    record_path: str | None = None
    record_sha256: str | None = None
    usage: dict | None = None
    provider_reported_cost_usd: int | float | None = None
    ended_at: str | None = None

    @property
    def expected_record_path(self) -> str:
        return f"{self.record_dir}/attempt-{self.call_id}-{self.model_attempt}.json"


def _call_path(sequence: int) -> str:
    return f"calls/{sequence:012d}.json"


def _watermark(store: JobStore) -> int | None:
    data = store.read_record(_WATERMARK, missing_ok=True)
    if data is None:
        return None
    if set(data) != {"reserved"} or type(data["reserved"]) is not int or data["reserved"] < 0:
        raise DispatchError("Invalid call ledger high-water mark")
    return data["reserved"]


def _read_call(store: JobStore, path: Path, sequence: int) -> CallRecord:
    try:
        call = CallRecord(**store.read_record(_call_path(sequence)))
        if (path.name != Path(_call_path(sequence)).name or type(call.sequence) is not int
                or call.sequence != sequence or call.scope not in {"batch", "grouping"}
                or not _hex_id(call.authorization_sha256, 64) or not _hex_id(call.binding_sha256, 64)
                or not _hex_id(call.attempt_id, 32) or not _hex_id(call.call_id, 32)
                or type(call.model_attempt) is not int or call.model_attempt < 1
                or call.status not in (_OUTCOMES | {"reserved"})):
            raise ValueError
        store.path(call.expected_record_path)
        if call.status == "reserved":
            if any(value is not None for value in (call.record_path, call.record_sha256, call.usage,
                                                  call.provider_reported_cost_usd, call.ended_at)):
                raise ValueError
        elif (call.record_path != call.expected_record_path or not _hex_id(call.record_sha256, 64)
              or not isinstance(call.ended_at, str)):
            raise ValueError
    except (TypeError, ValueError) as exc:
        raise DispatchError("Invalid call reservation record") from exc
    return call


def _recorded_outcome(call: CallRecord, record: dict, *, digest: str | None = None) -> CallRecord:
    try:
        if (type(record["schema_version"]) is not int or record["schema_version"] != SCHEMA_VERSION
             or record["run_id"] != call.attempt_id or type(record["attempt"]) is not int
             or (record["call_id"], record["attempt"], record["stage"], record["engine"],
             record["model"], record["effort"], record["started_at"]) != (
                call.call_id, call.model_attempt, call.stage, call.engine, call.model, call.effort, call.started_at,
             ) or record["status"] not in _OUTCOMES or not isinstance(record["ended_at"], str)):
            raise ValueError
        return replace(
            call, status=record["status"], record_path=call.expected_record_path,
            record_sha256=digest or content_hash(record), usage=record["usage"],
            provider_reported_cost_usd=record["provider_reported_cost_usd"], ended_at=record["ended_at"],
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise DispatchError("Recorded model outcome does not match its call reservation") from exc


def _read_attempt(path: Path) -> dict:
    raw = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_strict_object)
    if not isinstance(raw, dict):
        raise ValueError
    return raw


# Status verifiers read only these fields, plus the cache-write details below.
STATUS_FIELDS = (
    "schema_version", "run_id", "attempt", "call_id", "stage", "engine", "model", "effort",
    "started_at", "ended_at", "status", "usage", "provider_reported_cost_usd",
    "invocation_id", "source_id", "chunk_id", "upstream_lineage", "input_file_hashes",
)


def _status_metadata(path: Path) -> tuple[dict, str]:
    """Keep only fields used to check the ledger, index, inputs and usage."""
    raw = _read_attempt(path)
    metadata = {key: raw[key] for key in STATUS_FIELDS if key in raw}
    usage = raw.get("raw_provider_usage")
    if isinstance(usage, dict):
        metadata["raw_provider_usage"] = {
            "prompt_tokens_details": usage.get("prompt_tokens_details"),
            "cache_write_input_tokens": usage.get("cache_write_input_tokens"),
        }
    return metadata, content_hash(raw)


def _verified_record(store: JobStore, call: CallRecord, *, metadata: bool) -> tuple[dict, CallRecord] | None:
    try:
        path = store.path(call.expected_record_path)
        if metadata and dashboard_active() and call.status != "reserved":
            raw, digest = read_status_file(path, _status_metadata)
        else:
            raw, digest = _read_attempt(path), None
    except FileNotFoundError:
        if call.status == "reserved":
            return None
        raise DispatchError(f"Missing model record for reservation {call.sequence}") from None
    except (OSError, ValueError) as exc:
        raise DispatchError(f"Cannot read model record for reservation {call.sequence}") from exc
    recorded = _recorded_outcome(call, raw, digest=digest)
    if call.status != "reserved" and recorded != call:
        raise DispatchError(f"Model record differs from reservation {call.sequence}")
    # Older attempts kept GPT writes only in the full provider metadata.
    # Reuse the verification read without changing the sealed ledger or its hash.
    # Record every checked call, so the usage report reads each one once.
    usage = recorded.usage
    if call.engine == "codex" and isinstance(usage, dict) and "cache_write_tokens" not in usage:
        provider_usage = raw.get("raw_provider_usage")
        store.historical_usage[recorded.record_sha256] = (
            llm.with_cache_writes(usage, provider_usage) if isinstance(provider_usage, dict) else usage
        )
    return raw, recorded


def verify_call_record(store: JobStore, call: CallRecord, *, metadata: bool = False) -> dict | None:
    """Check a saved attempt and return it, or None for a reservation without one.

    Callers get the full saved record unless they pass `metadata=True`. Under
    dashboard status, those callers get only `STATUS_FIELDS` for a finished
    call. Opt in only where every field read is one of them.
    """
    verified = _verified_record(store, call, metadata=metadata)
    return None if verified is None else verified[0]


def _recover_outcome(store: JobStore, call: CallRecord) -> CallRecord:
    if call.status != "reserved":
        return call
    verified = _verified_record(store, call, metadata=True)
    return call if verified is None else verified[1]


def usage_call(store: JobStore, call: CallRecord) -> CallRecord:
    """Count a published outcome even if its reservation update was interrupted.

    A GPT outcome without a ledger cache-write count takes any count its saved
    record holds. That applies to every outcome, including attempts that status
    does not otherwise verify, and leaves the sealed ledger unchanged.
    """
    outcome = _recover_outcome(store, call)
    if (outcome.status != "reserved" and outcome.engine == "codex" and isinstance(outcome.usage, dict)
            and "cache_write_tokens" not in outcome.usage and outcome.record_sha256 not in store.historical_usage):
        try:
            _verified_record(store, outcome, metadata=True)
        except BatchError:
            # Status verification reports a record that differs from its
            # ledger entry. Usage counts only the ledger's figures for it.
            pass
    if outcome.record_sha256 in store.historical_usage:
        return replace(outcome, usage=store.historical_usage[outcome.record_sha256])
    return outcome


def read_calls(store: JobStore, *, recover_outcomes: bool = True) -> tuple[CallRecord, ...]:
    """Read an offline snapshot. Even a reservation without an outcome counts."""
    high = _watermark(store)
    if high is None and (store.path(_BATCH_AUTHORIZATION).exists()
                         or any(store.path("authorizations").glob("*.json"))):
        high = _watermark(store)
        if high is None:
            raise DispatchError("Missing call ledger high-water mark")
    paths = sorted(store.path("calls").glob("*.json"))
    if high is None:
        if paths:
            raise DispatchError("Missing call ledger high-water mark")
        return ()
    if len(paths) < high:
        raise DispatchError("A previous call reservation is missing")
    calls = []
    approvals = {}
    attempts = {}
    grouping_requests = set()
    job_id = store.read_state().job_id if paths else None
    for sequence, path in enumerate(paths, 1):
        call = _read_call(store, path, sequence)
        if call.attempt_id not in attempts:
            attempts[call.attempt_id] = store.read_attempt(call.attempt_id)
        attempt = attempts[call.attempt_id]
        parent_stages = {"grouping"} if call.scope == "grouping" else _BATCH_ATTEMPT_STAGES
        if (attempt.stage not in parent_stages or attempt.binding_sha256 != call.binding_sha256
                or (call.scope == "batch" and (attempt.stage == RECONCILE_STAGE) != (call.stage == NEARLEAF_STAGE))):
            raise DispatchError("Call reservation does not match its batch attempt")
        if call.authorization_sha256 not in approvals:
            if call.scope == "grouping":
                approval = read_grouping_authorization(store, call.binding_sha256)
            else:
                approval = BatchAuthorization.from_payload(
                    store.read_record(f"authorizations/batch-{call.authorization_sha256}.json"),
                )
            if (approval is None or approval.job_id != job_id
                    or content_hash(approval) != call.authorization_sha256):
                raise DispatchError("Call reservation does not match a recorded owner authorization")
            approvals[call.authorization_sha256] = approval
        approval = approvals[call.authorization_sha256]
        if isinstance(approval, GroupingAuthorization):
            if (call.scope != "grouping" or call.binding_sha256 != approval.request_sha256
                    or call.stage != "group_resolver" or call.model_attempt != 1
                    or call.binding_sha256 in grouping_requests):
                raise DispatchError("Invalid grouping call reservation")
            grouping_requests.add(call.binding_sha256)
        elif (call.scope != "batch" or call.binding_sha256 != approval.plan_sha256
              or sequence > approval.call_limit):
            raise DispatchError("Invalid authorized batch call reservation")
        calls.append(_recover_outcome(store, call) if recover_outcomes else call)
    return tuple(calls)


def check_request_settings(raw: dict, access: ModelAccess | None) -> None:
    expected = request_settings(access)
    if raw["configuration"].get("request_settings") != expected:
        raise DispatchError("Request layout or provider settings differ from the approved plan")
    if expected is not None:
        size = raw.get("reusable_bytes")
        prompt = raw["full_prompt"].encode("utf-8")
        if (type(size) is not int or not 0 < size < len(prompt)
                or hashlib.sha256(prompt[:size]).hexdigest() != raw.get("reusable_sha256")
                or content_hash(raw["configuration"]) != raw["configuration_hash"]):
            raise DispatchError("Inconsistent optimized request metadata")


class BatchDispatch:
    """Bind the engine's attempt observer to an owner-approved job operation."""

    def __init__(
        self, writer: JobWriter, approval: BatchAuthorization | GroupingAuthorization,
        settings: dict[str, ModelSettings], *, plan: BatchPlan | None = None,
    ):
        self.writer = writer
        self.approval = approval
        self.approval_sha256 = content_hash(approval)
        self.settings = settings
        self.plan = plan
        self.scope = "batch" if plan is not None else "grouping"
        self.binding = plan.sha256 if plan is not None else approval.request_sha256
        self.implementation = dict(plan.implementation) if plan is not None else {}
        self.prompts = {} if plan is None else {
            "analyze": {plan.settings.analyze_prompt},
            "checker": {f"prompts/{run.CHECK_PROMPT.name}"},
            "arbiter": {f"prompts/{run.ARBITER_PROMPT.name}"},
            "visual_verifier": {f"prompts/{run.QUOTE_VISUAL_PROMPT.name}"},
            "shared_evidence": {f"prompts/{sharedevidence.SELECT_EVIDENCE_PROMPT.name}"},
            NEARLEAF_STAGE: {f"prompts/{reconcile.RECONCILE_NEARLEAF_PROMPT.name}"},
        }
        if plan is not None and Path(plan.settings.analyze_prompt).name in run._QUALIFIER_ANALYZE_PROMPT_NAMES:
            self.prompts["visual_verifier"].add(f"prompts/{run.QUALIFIER_VISUAL_PROMPT.name}")
        self.implementation_hash = provenance.implementation_hash(
            {name: digest for name, digest in self.implementation.items() if name != "results_schema.json"},
        )
        # Sequences each attempt reserved through this dispatch. Concurrent
        # attempts interleave in the ledger, so calls are selected by attempt.
        self._attempt_sequences: dict[str, list[int]] = {}
        self._read_ledger()
        writer.seal_record(_archive_path(approval), approval)

    @classmethod
    def for_batch(
        cls, writer: JobWriter, plan: BatchPlan, authorization: BatchAuthorization | None,
    ) -> Self:
        if not isinstance(authorization, BatchAuthorization):
            raise DispatchError("Batch owner authorization is required")
        authorization.verify()
        frozen = writer.read_plan()
        if (authorization.job_id != frozen.job_id or authorization.plan_sha256 != frozen.sha256
                or plan.sha256 != frozen.sha256):
            raise DispatchError("Batch authorization must match this job and frozen plan")
        plan.verify()
        settings = {
            "analyze": plan.settings.analyze,
            "checker": plan.settings.checker,
            "arbiter": plan.settings.arbiter,
            "visual_verifier": plan.settings.quote_visual,
        }
        if plan.settings.evidence_gate:
            settings["shared_evidence"] = plan.settings.evidence
        if plan.settings.reconcile_calls_model and RECONCILE_STAGE in plan.outputs:
            settings[NEARLEAF_STAGE] = plan.settings.reconcile
        dispatch = cls(writer, authorization, settings, plan=plan)
        writer.write_record(_BATCH_AUTHORIZATION, authorization)
        return dispatch

    @classmethod
    def for_grouping(
        cls, writer: JobWriter, request_sha256: str, model_settings: ModelSettings,
        authorization: GroupingAuthorization | None,
    ) -> Self:
        if not isinstance(authorization, GroupingAuthorization):
            raise DispatchError("Grouping owner authorization is required")
        authorization.verify()
        state = writer.read_state()
        if authorization.job_id != state.job_id or authorization.request_sha256 != request_sha256:
            raise DispatchError("Grouping authorization must match this job and request")
        model_settings.verify()
        return cls(writer, authorization, {"group_resolver": model_settings})

    def _read_ledger(self) -> None:
        calls = read_calls(self.writer)
        self.used = len(calls)
        self.grouping_used = sum(call.scope == "grouping" and call.binding_sha256 == self.binding for call in calls)
        if _watermark(self.writer) != self.used:
            self.writer.write_record(_WATERMARK, {"reserved": self.used})

    def attempt_calls(self, attempt: AttemptRecord) -> tuple[CallRecord, ...]:
        """Read the reservations this dispatch made for one attempt, in sequence order."""
        calls = tuple(
            _read_call(self.writer, self.writer.path(_call_path(sequence)), sequence)
            for sequence in self._attempt_sequences.get(attempt.attempt_id, ())
        )
        if any(call.attempt_id != attempt.attempt_id or call.scope != self.scope
               or call.binding_sha256 != self.binding or call.authorization_sha256 != self.approval_sha256
               for call in calls):
            raise DispatchError("New call reservation does not match its batch attempt")
        return calls

    def _verify_attempt(self, attempt: AttemptRecord) -> None:
        stages = _BATCH_ATTEMPT_STAGES if self.plan is not None else {"grouping"}
        if (attempt.status != "running" or attempt.binding_sha256 != self.binding or attempt.stage not in stages
                or self.writer.read_attempt(attempt.attempt_id) != attempt):
            raise DispatchError("Dispatch requires a running attempt for the approved job operation")
        if self.plan is None:
            return
        if attempt.stage == RECONCILE_STAGE:
            if attempt.unit_id is not None or RECONCILE_STAGE not in self.plan.outputs:
                raise DispatchError("Reconciliation dispatch requires the plan's reconciliation attempt")
        elif not any(unit.unit_id == attempt.unit_id for unit in self.plan.units):
            raise DispatchError("Dispatch attempt unit is absent from the frozen plan")

    def bind(
        self, attempt: AttemptRecord, context: RecordingContext, *,
        verify_request: Callable[[dict], None] | None = None,
    ) -> RecordingContext:
        return replace(context, request_settings=request_settings(self.plan.model_access if self.plan else None),
                       reserve_attempt=self.reservation(attempt, context, verify_request=verify_request))

    def reservation(
        self, attempt: AttemptRecord, context: RecordingContext, *,
        verify_request: Callable[[dict], None] | None = None,
    ) -> AttemptReservation:
        """Return the hook that reserves each of the attempt's model calls before dispatch.

        Worker processes reach the same hook through the coordinating writer.
        """
        self._verify_attempt(attempt)
        try:
            record_dir = context.record_dir.absolute().relative_to(self.writer.root).as_posix()
            self.writer.path(record_dir)
        except (BatchError, ValueError) as exc:
            raise DispatchError("Model recording directory must be inside the private job") from exc
        if context.reserve_attempt is not None:
            raise DispatchError("Model recording context already reserves calls")

        def reserve(call_context: RecordingContext, raw: dict) -> AttemptCompletion:
            try:
                self._verify_attempt(attempt)
                if call_context.record_dir.absolute() != self.writer.path(record_dir):
                    raise DispatchError("Model recording directory changed after binding")
                self._verify_model(raw)
                if self.plan is not None and (attempt.stage == RECONCILE_STAGE) != (raw["stage"] == NEARLEAF_STAGE):
                    raise DispatchError("Only the near-leaf step dispatches from reconciliation")
                if verify_request is not None:
                    verify_request(raw)
                call = self._reserve(attempt, record_dir, raw)
            except DispatchError:
                raise
            except (BatchError, OSError) as exc:
                raise DispatchError(str(exc)) from exc

            def complete(path: Path, record: dict) -> None:
                if path.absolute() != self.writer.path(call.expected_record_path):
                    raise DispatchError("Saved model attempt path does not match its reservation")
                finished = _recorded_outcome(call, record)
                try:
                    self.writer.write_record(_call_path(call.sequence), finished)
                except (BatchError, OSError) as exc:
                    raise DispatchError("Could not finish the call reservation") from exc

            return complete

        return reserve

    def _verify_model(self, raw: dict) -> None:
        check_request_settings(raw, self.plan.model_access if self.plan else None)
        if self.settings.get(raw["stage"]) != ModelSettings(raw["engine"], raw["model"], raw["effort"]):
            raise DispatchError("Dispatch settings do not match the frozen model settings")
        if self.plan is not None:
            prompt_name = f"prompts/{raw['prompt_file_name']}"
            if (raw["implementation_hash"] != self.implementation_hash
                    or prompt_name not in self.prompts.get(raw["stage"], ())
                    or raw["prompt_file_hash"] != self.implementation.get(prompt_name)
                    or Path(raw["prompt_file"]) != (PACKAGE_ROOT / prompt_name).resolve()):
                raise DispatchError("Dispatch code, prompt or taxonomy does not match the frozen plan")
        elif raw["attempt"] != 1 or raw["configuration"]["max_repair_attempts"] != 0:
            raise DispatchError("Grouping dispatch requires repairs to be disabled")

    def _reserve(self, attempt: AttemptRecord, record_dir: str, raw: dict) -> CallRecord:
        high = _watermark(self.writer)
        if high is None:
            raise DispatchError("Missing call ledger high-water mark")
        if high != self.used:
            self._read_ledger()
        if self.writer.read_record(_archive_path(self.approval)) != jsonable(self.approval):
            raise DispatchError("Recorded owner authorization changed")
        if isinstance(self.approval, BatchAuthorization):
            if self.writer.read_record(_BATCH_AUTHORIZATION) != jsonable(self.approval):
                raise DispatchError("Active batch authorization changed")
            used = self.used
        else:
            if self.writer.read_plan(missing_ok=True) is not None:
                raise DispatchError("Grouping dispatch is closed after freezing the batch plan")
            used = self.grouping_used
        if used >= self.approval.call_limit:
            raise DispatchError(f"Authorized {self.scope} call limit exhausted ({used} used)")

        call = CallRecord(
            sequence=self.used + 1, attempt_id=attempt.attempt_id, scope=self.scope,
            binding_sha256=self.binding, authorization_sha256=self.approval_sha256,
            stage=raw["stage"], engine=raw["engine"], model=raw["model"], effort=raw["effort"],
            call_id=raw["call_id"], model_attempt=raw["attempt"], record_dir=record_dir, started_at=raw["started_at"],
        )
        self.writer.seal_record(_call_path(call.sequence), call)
        self.writer.write_record(_WATERMARK, {"reserved": call.sequence})
        self.used = call.sequence
        self.grouping_used += self.scope == "grouping"
        self._attempt_sequences.setdefault(attempt.attempt_id, []).append(call.sequence)
        return call
