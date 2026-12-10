"""Per-source digests for a summary run, one engine call set per included source.

Each included source is digested by `summarize.run_digests` with its unit's
verified run directory, the batch's authoritative `results.json` and `only`
set to that source. Each attempt writes under
`work/digests/<source_id>/<attempt_id>/` in the summary store: the digest at
`output/<source_id>.json`, its provenance at `output/provenance/digest.md`
and its model records under `model-records/`. A digest receipt at
`checkpoints/digests/<source_id>.json` covers every file in the attempt
directory and carries `receipt_details(plan, attempt_id, source_id=...,
unit_receipt_sha256=...)`.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from marketsrecon.batch_store import JobStore, Receipt
from marketsrecon.llm import Runner
from marketsrecon.summary_dispatch import SummaryDispatch
from marketsrecon.summary_plan import SummaryPlan
from marketsrecon.summary_store import SummaryWriter, VerifiedBatch


@dataclass(frozen=True, slots=True)
class DigestCheckpoint:
    """A verified digest receipt and the absolute path of its digest JSON."""

    source_id: str
    receipt: Receipt
    digest: Path

    @property
    def attempt_id(self) -> str:
        return self.receipt.details["attempt_id"]


def verify_digests(
    store: JobStore, plan: SummaryPlan, batch: VerifiedBatch, *, active: bool = False,
) -> dict[str, DigestCheckpoint]:
    """Verify every published digest receipt, keyed by source ID in plan order.

    Each receipt must match the plan, the current batch inputs and its
    artifact hashes. A completed digest attempt without a receipt fails.
    With `active`, receipts another writer may still publish are skipped.
    """
    if not any(store.path("checkpoints/digests").glob("*.json")):
        return {}
    raise NotImplementedError("Digest receipt verification is not implemented yet")


def run_digest_stage(
    writer: SummaryWriter, plan: SummaryPlan, batch: VerifiedBatch, dispatch: SummaryDispatch, *,
    runner: Runner | None,
) -> dict[str, DigestCheckpoint]:
    """Reuse verified digests and digest every other included source in a new attempt.

    Calls `verify_source_run` before each digest call and passes an explicit
    recording context inside the attempt directory, bound through `dispatch`.
    Returns every included source's verified checkpoint in plan order.
    """
    raise NotImplementedError("The digest stage is not implemented yet")
