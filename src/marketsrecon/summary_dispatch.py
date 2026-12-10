"""Owner approval and durable call reservations for summary runs.

A summary run has its own owner authorization, bound to the exact summary
plan hash, and its own cumulative call ledger in the summary store. The
limit covers every reservation: attempts, repairs, retries and resumes.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Self

from marketsrecon.batch_dispatch import DispatchError, _Authorization, _hex_id
from marketsrecon.batch_plan import BatchError
from marketsrecon.batch_store import AttemptRecord, JobStore
from marketsrecon.recording import RecordingContext, content_hash
from marketsrecon.summary_plan import SummaryPlan, validate_summary_id
from marketsrecon.summary_store import SummaryStore, SummaryWriter


SUMMARY_AUTHORIZATION = "authorization.json"
SUMMARY_WATERMARK = "call-watermark.json"
SUMMARY_CALL_SCOPE = "summary"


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


def read_summary_calls(store: JobStore) -> tuple:
    """Read the summary call ledger offline. Even a reservation without an outcome counts.

    Returns the reservations in sequence order. An empty ledger (no
    reservations and no high-water mark above zero) returns an empty tuple.
    """
    watermark = store.read_record(SUMMARY_WATERMARK, missing_ok=True)
    if not any(store.path("calls").glob("*.json")) and (watermark is None or watermark == {"reserved": 0}):
        return ()
    raise NotImplementedError("Summary call ledger verification is not implemented yet")


class SummaryDispatch:
    """Bind the engine's attempt observer to an owner-approved summary run.

    `used` is the number of reservations in the summary ledger, including
    every earlier attempt, repair, retry and resume.
    """

    used: int

    @classmethod
    def for_summary(
        cls, writer: SummaryWriter, plan: SummaryPlan, authorization: SummaryAuthorization | None,
    ) -> Self:
        """Require an approval for this exact plan, record it, and open the ledger.

        Writes the active approval and its archive copy and brings the ledger's
        high-water mark up to date before any model call.
        """
        if not isinstance(authorization, SummaryAuthorization):
            raise DispatchError("Summary owner authorization is required")
        authorization.verify()
        frozen = writer.read_plan()
        if (authorization.job_id != frozen.job_id or authorization.summary_id != frozen.summary_id
                or authorization.plan_sha256 != frozen.sha256 or plan.sha256 != frozen.sha256):
            raise DispatchError("Summary authorization must match this summary plan")
        raise NotImplementedError("Summary dispatch is not implemented yet")

    def bind(self, attempt: AttemptRecord, context: RecordingContext) -> RecordingContext:
        """Return `context` with a reservation hook that records each call before dispatch.

        Each reservation verifies that the attempt is running and belongs to
        the plan, that the record directory lies inside the summary store, that
        the model settings equal the frozen stage settings (`digest` or
        `firm_page`), that the prompt file and implementation hashes equal the
        frozen implementation, and that the cumulative limit is not exhausted.
        """
        raise NotImplementedError("Summary dispatch is not implemented yet")
