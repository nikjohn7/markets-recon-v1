"""Owner approval and durable call reservations for summary runs.

A summary run has its own owner authorization, bound to the exact summary
plan hash, and its own cumulative call ledger in the summary store. The
limit covers every reservation: attempts, repairs, retries and resumes.

Ledger layout inside the summary store:

    authorization.json                    the active SummaryAuthorization
    authorizations/summary-<sha256>.json  every approval a run has used
    calls/<sequence>.json                 sealed CallRecord, scope "summary"
    call-watermark.json                   {"reserved": <highest sequence>}

Each call record names the summary plan hash as its binding, the content
hash of the archived approval it was reserved under, and the running digest
or firm page attempt that made it. Summary calls never enter the batch
job's own ledger.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Self

from marketsrecon import provenance, summarize
from marketsrecon.batch_dispatch import (
    check_request_settings,
    _OUTCOMES,
    CallRecord,
    DispatchError,
    _Authorization,
    _call_path,
    _hex_id,
    _recorded_outcome,
    _watermark,
    verify_call_record,
)
from marketsrecon.batch_plan import BatchError, ModelSettings
from marketsrecon.batch_store import AttemptRecord, JobStore
from marketsrecon.model_access import request_settings
from marketsrecon.recording import AttemptCompletion, AttemptReservation, RecordingContext, content_hash, jsonable
from marketsrecon.resources import PACKAGE_ROOT
from marketsrecon.summary_plan import SummaryPlan, validate_summary_id
from marketsrecon.summary_store import (
    DIGEST_STAGE,
    FIRM_PAGE_STAGE,
    SummaryStore,
    SummaryWriter,
    digest_attempt_root,
    firm_page_attempt_root,
)


SUMMARY_AUTHORIZATION = "authorization.json"
SUMMARY_WATERMARK = "call-watermark.json"
SUMMARY_CALL_SCOPE = "summary"
# Attempt stage -> the prompt each of its model calls must use.
SUMMARY_PROMPTS = {
    DIGEST_STAGE: f"prompts/{summarize.DIGEST_PROMPT.name}",
    FIRM_PAGE_STAGE: f"prompts/{summarize.FIRM_PAGE_PROMPT.name}",
}


@dataclass(frozen=True, slots=True)
class SummaryAuthorization(_Authorization):
    """Owner approval for one summary plan: `{"job_id", "summary_id", "plan_sha256", "call_limit"}`."""

    summary_id: str
    plan_sha256: str
    call_limit: int

    def verify(self) -> None:
        _Authorization.verify(self)
        try:
            validate_summary_id(self.summary_id)
        except BatchError as exc:
            raise DispatchError("Invalid authorization summary ID") from exc
        if not _hex_id(self.plan_sha256, 64):
            raise DispatchError("Invalid authorization summary plan hash")
        if type(self.call_limit) is not int or self.call_limit < 0:
            raise DispatchError("The authorization call limit must be a non-negative integer")


def summary_authorization_archive_path(approval: SummaryAuthorization) -> str:
    """Archive path for an approval, kept for every approval a run has used."""
    return f"authorizations/summary-{content_hash(approval)}.json"


def read_summary_authorization(store: SummaryStore) -> SummaryAuthorization | None:
    """Read the active approval and check it against the plan and its archive copy."""
    payload = store.read_record(SUMMARY_AUTHORIZATION, missing_ok=True)
    if payload is None:
        return None
    approval = SummaryAuthorization.from_payload(payload)
    plan = store.read_plan()
    if (approval.job_id != plan.job_id or approval.summary_id != plan.summary_id
            or approval.plan_sha256 != plan.sha256
            or store.read_record(summary_authorization_archive_path(approval)) != payload):
        raise DispatchError("Recorded summary authorization does not match this summary plan")
    return approval


def _read_archived_authorization(store: JobStore, plan: SummaryPlan, authorization_sha256: str) -> SummaryAuthorization:
    try:
        approval = SummaryAuthorization.from_payload(
            store.read_record(f"authorizations/summary-{authorization_sha256}.json"),
        )
    except BatchError as exc:
        raise DispatchError("Call reservation does not match a recorded owner authorization") from exc
    if (content_hash(approval) != authorization_sha256 or approval.job_id != plan.job_id
            or approval.summary_id != plan.summary_id or approval.plan_sha256 != plan.sha256):
        raise DispatchError("Call reservation does not match a recorded owner authorization")
    return approval


def stage_settings(plan: SummaryPlan, stage: str) -> ModelSettings | None:
    """The frozen model settings for a summary attempt stage, or None when it makes no model calls."""
    if stage == DIGEST_STAGE:
        return plan.settings.digest
    if stage == FIRM_PAGE_STAGE and "firm_pages" in plan.stages:
        return plan.settings.firm_page
    return None


def item_attempt_root(plan: SummaryPlan, attempt: AttemptRecord) -> Path:
    """The store-relative directory of a planned digest or firm page attempt.

    Refuses an attempt whose stage makes no model calls or whose `unit_id`
    is not a planned source ID (digest) or planned firm page name (firm page).
    """
    if attempt.stage == DIGEST_STAGE:
        if not any(source.source_id == attempt.unit_id for source in plan.sources):
            raise DispatchError(f"Digest attempt names a source absent from the summary plan: {attempt.unit_id}")
        return digest_attempt_root(attempt.unit_id, attempt.attempt_id)
    if attempt.stage == FIRM_PAGE_STAGE:
        if "firm_pages" not in plan.stages or not any(firm.page == attempt.unit_id for firm in plan.firms):
            raise DispatchError(f"Firm page attempt names a page absent from the summary plan: {attempt.unit_id}")
        return firm_page_attempt_root(attempt.unit_id, attempt.attempt_id)
    raise DispatchError(f"Summary {attempt.stage} attempts make no model calls")


def _inside(record_dir: str, root: Path) -> bool:
    path, base = PurePosixPath(record_dir), PurePosixPath(root.as_posix())
    return path != base and path.is_relative_to(base)


def _read_summary_call(store: JobStore, sequence: int) -> CallRecord:
    try:
        call = CallRecord(**store.read_record(_call_path(sequence)))
        if (type(call.sequence) is not int or call.sequence != sequence or call.scope != SUMMARY_CALL_SCOPE
                or not _hex_id(call.authorization_sha256, 64) or not _hex_id(call.binding_sha256, 64)
                or not _hex_id(call.attempt_id, 32) or not _hex_id(call.call_id, 32)
                or call.stage not in SUMMARY_PROMPTS
                or type(call.model_attempt) is not int or call.model_attempt < 1
                or not isinstance(call.record_dir, str) or not isinstance(call.started_at, str)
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
    except (BatchError, TypeError, ValueError) as exc:
        raise DispatchError(f"Invalid summary call reservation record: {sequence}") from exc
    return call


def _check_call(
    plan: SummaryPlan, call: CallRecord, attempt: AttemptRecord, approval: SummaryAuthorization,
) -> None:
    """Check one reservation against its attempt, its approval and the frozen plan."""
    if (call.binding_sha256 != plan.sha256 or attempt.attempt_id != call.attempt_id
            or attempt.binding_sha256 != plan.sha256 or attempt.stage != call.stage
            or not _inside(call.record_dir, item_attempt_root(plan, attempt))):
        raise DispatchError(f"Summary call reservation {call.sequence} does not match its summary attempt")
    if call.sequence > approval.call_limit:
        raise DispatchError(f"Summary call reservation {call.sequence} exceeds its authorized call limit")
    if stage_settings(plan, call.stage) != ModelSettings(call.engine, call.model, call.effort):
        raise DispatchError(f"Summary call reservation {call.sequence} does not use the frozen model settings")


def read_summary_calls(store: SummaryStore, *, recover_outcomes: bool = True) -> tuple[CallRecord, ...]:
    """Verify and read the whole summary call ledger offline, without a writer.

    Returns every reservation in sequence order. Even a reservation without
    an outcome counts. Checks that sequences are contiguous from one and agree
    with the high-water mark (one sealed reservation above it is accepted
    after a stop between the two writes), that each call has the summary
    scope and the plan binding, that it names an archived approval for this
    job, summary and plan whose limit covers its sequence, that its attempt
    is a planned digest or firm page attempt whose directory holds its record
    directory, that its model settings are frozen for its stage, and that
    every finished outcome equals its saved model attempt record. With
    `recover_outcomes`, a reservation whose model record was saved before a
    stop is returned with that recorded outcome.
    """
    high = _watermark(store)
    paths = sorted(store.path("calls").glob("*.json"))
    if high is None:
        if (paths or store.path(SUMMARY_AUTHORIZATION).exists()
                or any(store.path("authorizations").glob("*.json"))):
            raise DispatchError("Missing summary call ledger high-water mark")
        return ()
    if len(paths) < high:
        raise DispatchError("A previous summary call reservation is missing")
    if len(paths) > high + 1:
        # A writer in another process can reserve more calls between reading
        # the high-water mark and listing the calls, so bound the listing by
        # the mark read after it. With the writer held, the mark cannot move
        # and this check stays strict.
        high = max(high, _watermark(store) or 0)
    if len(paths) > high + 1:
        raise DispatchError("Summary call ledger holds reservations above its high-water mark")
    if [path.name for path in paths] != [Path(_call_path(sequence)).name for sequence in range(1, len(paths) + 1)]:
        raise DispatchError("Summary call reservations are not contiguous")
    if not paths:
        return ()
    plan = store.read_plan()
    approvals: dict[str, SummaryAuthorization] = {}
    attempts: dict[str, AttemptRecord] = {}
    calls = []
    for sequence in range(1, len(paths) + 1):
        call = _read_summary_call(store, sequence)
        if call.attempt_id not in attempts:
            attempts[call.attempt_id] = store.read_attempt(call.attempt_id)
        if call.authorization_sha256 not in approvals:
            approvals[call.authorization_sha256] = _read_archived_authorization(
                store, plan, call.authorization_sha256,
            )
        _check_call(plan, call, attempts[call.attempt_id], approvals[call.authorization_sha256])
        raw = verify_call_record(store, call, metadata=True)
        if recover_outcomes and call.status == "reserved" and raw is not None:
            call = _recorded_outcome(call, raw)
        calls.append(call)
    return tuple(calls)


def verify_attempt_calls(
    store: SummaryStore, attempt: AttemptRecord, calls: tuple[CallRecord, ...] | None = None,
) -> tuple[CallRecord, ...]:
    """Prove that an item attempt's saved model records are exactly its finished reservations.

    `calls` defaults to `read_summary_calls(store)`; pass an already verified
    ledger to avoid reading it again. Returns the attempt's reservations in
    sequence order after checking that each one has a finished outcome equal
    to its saved model record, and that the model records in the attempt's
    `model-records/` directory (every JSON file but `index.json`) are exactly
    the ones its reservations name, so no unreserved call contributed. Other
    files in the attempt directory, such as a digest whose source ID starts
    with `attempt-`, are not model records. The attempt must be a planned digest
    or firm page attempt for this summary plan.
    """
    plan = store.read_plan()
    root = item_attempt_root(plan, attempt)
    if attempt.binding_sha256 != plan.sha256 or store.read_attempt(attempt.attempt_id) != attempt:
        raise DispatchError("Attempt does not belong to this summary plan")
    ledger = read_summary_calls(store) if calls is None else calls
    selected = tuple(call for call in ledger if call.attempt_id == attempt.attempt_id)
    for call in selected:
        if call.status == "reserved":
            raise DispatchError(f"Summary call reservation {call.sequence} has no recorded outcome")
        if verify_call_record(store, call, metadata=True) is None:
            raise DispatchError(f"Missing model record for summary call reservation {call.sequence}")
    directory = store.path(root / "model-records")
    saved = {
        path.relative_to(store.root).as_posix() for path in directory.glob("*.json") if path.name != "index.json"
    } if directory.is_dir() else set()
    if saved != {call.expected_record_path for call in selected}:
        raise DispatchError(f"Saved model records differ from the reservations of attempt {attempt.attempt_id}")
    return selected


class SummaryDispatch:
    """Bind the engine's attempt observer to an owner-approved summary run.

    `used` is the number of reservations in the summary ledger, including
    every earlier attempt, repair, retry and resume.
    """

    used: int

    def __init__(self, writer: SummaryWriter, plan: SummaryPlan, approval: SummaryAuthorization):
        self.writer = writer
        self.plan = plan
        self.approval = approval
        self.approval_sha256 = content_hash(approval)
        self.implementation = dict(plan.implementation)
        self.implementation_hash = provenance.implementation_hash(
            {name: digest for name, digest in self.implementation.items() if name != "results_schema.json"},
        )
        # Sequences each attempt reserved through this dispatch. Concurrent
        # attempts interleave in the ledger, so calls are selected by attempt.
        self._attempt_sequences: dict[str, list[int]] = {}
        self._read_ledger()

    @classmethod
    def for_summary(
        cls, writer: SummaryWriter, plan: SummaryPlan, authorization: SummaryAuthorization | None,
    ) -> Self:
        """Require an approval for this exact plan, record it, and open the ledger.

        Writes the active approval and its archive copy and brings the ledger's
        high-water mark up to date before any model call. A later approval for
        the same plan may raise or lower the limit; calls already used still
        count against it.
        """
        if not isinstance(authorization, SummaryAuthorization):
            raise DispatchError("Summary owner authorization is required")
        authorization.verify()
        frozen = writer.read_plan()
        if (authorization.job_id != frozen.job_id or authorization.summary_id != frozen.summary_id
                or authorization.plan_sha256 != frozen.sha256 or plan.sha256 != frozen.sha256):
            raise DispatchError("Summary authorization must match this summary plan")
        dispatch = cls(writer, frozen, authorization)
        writer.seal_record(summary_authorization_archive_path(authorization), authorization)
        writer.write_record(SUMMARY_AUTHORIZATION, authorization)
        return dispatch

    def _read_ledger(self) -> None:
        self.used = len(read_summary_calls(self.writer, recover_outcomes=False))
        if _watermark(self.writer) != self.used:
            self.writer.write_record(SUMMARY_WATERMARK, {"reserved": self.used})

    def attempt_calls(self, attempt: AttemptRecord) -> tuple[CallRecord, ...]:
        """Read the reservations this dispatch made for `attempt`, in sequence order.

        Each reservation must have been made under this dispatch's approval
        for this plan.
        """
        approval = _read_archived_authorization(self.writer, self.plan, self.approval_sha256)
        calls = []
        for sequence in self._attempt_sequences.get(attempt.attempt_id, ()):
            call = _read_summary_call(self.writer, sequence)
            if call.attempt_id != attempt.attempt_id or call.authorization_sha256 != self.approval_sha256:
                raise DispatchError("New summary call reservation does not match its item attempt")
            _check_call(self.plan, call, attempt, approval)
            calls.append(call)
        return tuple(calls)

    def _verify_attempt(self, attempt: AttemptRecord) -> Path:
        if (attempt.status != "running" or attempt.binding_sha256 != self.plan.sha256
                or attempt.stage not in SUMMARY_PROMPTS or self.writer.read_attempt(attempt.attempt_id) != attempt):
            raise DispatchError("Dispatch requires a running digest or firm page attempt for this summary plan")
        return item_attempt_root(self.plan, attempt)

    def bind(self, attempt: AttemptRecord, context: RecordingContext) -> RecordingContext:
        """Return `context` with the reservation hook from `reservation`."""
        return replace(context, request_settings=request_settings(self.plan.model_access),
                       reserve_attempt=self.reservation(attempt, context))

    def reservation(self, attempt: AttemptRecord, context: RecordingContext) -> AttemptReservation:
        """Return a reservation hook that records each call before dispatch.

        Worker processes reach the same hook through the coordinating writer.

        `context` must name the attempt as its run ID and its stage, have a
        record directory strictly inside the item's attempt directory in the
        summary store, and not already reserve calls. Before each model call
        the hook re-verifies, in order: the attempt is still running and
        planned; the call's record directory is the bound one; the call's run
        ID and stage are the attempt's; engine, model and effort equal the
        frozen stage settings; the prompt is the stage's prompt with its
        frozen hash; the implementation hash equals the frozen implementation;
        a digest call names the attempt's source and a firm page call names
        none; the archived and active approvals are unchanged; and the
        cumulative limit is not exhausted. It then seals the reservation and
        advances the high-water mark. The completion callback finishes the
        reservation from the saved model record.
        """
        root = self._verify_attempt(attempt)
        try:
            record_dir = context.record_dir.absolute().relative_to(self.writer.root).as_posix()
            self.writer.path(record_dir)
        except (BatchError, ValueError) as exc:
            raise DispatchError("Model recording directory must be inside the summary store") from exc
        if not _inside(record_dir, root):
            raise DispatchError("Model recording directory must be inside the item's attempt directory")
        if context.run_id != attempt.attempt_id or context.stage != attempt.stage:
            raise DispatchError("Model recording context must name the summary attempt and its stage")
        if context.reserve_attempt is not None:
            raise DispatchError("Model recording context already reserves calls")

        def reserve(call_context: RecordingContext, raw: dict) -> AttemptCompletion:
            try:
                self._verify_attempt(attempt)
                if call_context.record_dir.absolute() != self.writer.path(record_dir):
                    raise DispatchError("Model recording directory changed after binding")
                self._verify_model(attempt, raw)
                call = self._reserve(attempt, record_dir, raw)
            except DispatchError:
                raise
            except (BatchError, OSError, KeyError, TypeError) as exc:
                raise DispatchError(str(exc)) from exc

            def complete(path: Path, record: dict) -> None:
                if path.absolute() != self.writer.path(call.expected_record_path):
                    raise DispatchError("Saved model attempt path does not match its reservation")
                finished = _recorded_outcome(call, record)
                try:
                    self.writer.write_record(_call_path(call.sequence), finished)
                except (BatchError, OSError) as exc:
                    raise DispatchError("Could not finish the summary call reservation") from exc

            return complete

        return reserve

    def _verify_model(self, attempt: AttemptRecord, raw: dict) -> None:
        check_request_settings(raw, self.plan.model_access)
        stage = attempt.stage
        if raw["run_id"] != attempt.attempt_id or raw["stage"] != stage:
            raise DispatchError("Model call stage does not match its summary attempt")
        if stage_settings(self.plan, stage) != ModelSettings(raw["engine"], raw["model"], raw["effort"]):
            raise DispatchError("Dispatch settings do not match the frozen summary model settings")
        prompt_name = SUMMARY_PROMPTS[stage]
        if (f"prompts/{raw['prompt_file_name']}" != prompt_name
                or raw["prompt_file_hash"] != self.implementation.get(prompt_name)
                or Path(raw["prompt_file"]) != (PACKAGE_ROOT / prompt_name).resolve()
                or raw["implementation_hash"] != self.implementation_hash):
            raise DispatchError("Dispatch code or prompt does not match the frozen summary plan")
        expected_source = attempt.unit_id if stage == DIGEST_STAGE else None
        if raw["source_id"] != expected_source:
            raise DispatchError("Model call source does not match its summary attempt")

    def _reserve(self, attempt: AttemptRecord, record_dir: str, raw: dict) -> CallRecord:
        high = _watermark(self.writer)
        if high is None:
            raise DispatchError("Missing summary call ledger high-water mark")
        if high != self.used:
            self._read_ledger()
        approval = jsonable(self.approval)
        if self.writer.read_record(summary_authorization_archive_path(self.approval)) != approval:
            raise DispatchError("Recorded summary owner authorization changed")
        if self.writer.read_record(SUMMARY_AUTHORIZATION) != approval:
            raise DispatchError("Active summary authorization changed")
        if self.used >= self.approval.call_limit:
            raise DispatchError(f"Authorized summary call limit exhausted ({self.used} used)")

        call = CallRecord(
            sequence=self.used + 1, attempt_id=attempt.attempt_id, scope=SUMMARY_CALL_SCOPE,
            binding_sha256=self.plan.sha256, authorization_sha256=self.approval_sha256,
            stage=raw["stage"], engine=raw["engine"], model=raw["model"], effort=raw["effort"],
            call_id=raw["call_id"], model_attempt=raw["attempt"], record_dir=record_dir, started_at=raw["started_at"],
        )
        self.writer.seal_record(_call_path(call.sequence), call)
        self.writer.write_record(SUMMARY_WATERMARK, {"reserved": call.sequence})
        self.used = call.sequence
        self._attempt_sequences.setdefault(attempt.attempt_id, []).append(call.sequence)
        return call
