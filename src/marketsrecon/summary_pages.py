"""Firm pages and the Word binder for a summary run.

Each expected firm page is written by `summarize.run_firmpages` in its own
attempt under `work/firm-pages/<page>/<attempt_id>/`, from exact copies of
the verified digests the firm needs in `digests/`, with outputs in `output/`
and model records under `model-records/`. A firm page receipt at
`checkpoints/firm-pages/<page>.json` carries `receipt_details(plan,
attempt_id, page=..., firm_key=..., digest_receipts=[[source_id, sha256], ...])`.

The binder runs `summarize.bind_pages` under `work/binder/<attempt_id>/` over
a `pages/` directory that holds exact copies of the verified firm pages and
nothing else, writing `output/binder.docx`. Its receipt at
`checkpoints/binder.json` carries `receipt_details(plan, attempt_id,
firm_page_receipts=[[page, sha256], ...])`.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from marketsrecon.batch_store import JobStore, Receipt
from marketsrecon.llm import Runner
from marketsrecon.summary_digests import DigestCheckpoint
from marketsrecon.summary_dispatch import SummaryDispatch
from marketsrecon.summary_plan import SummaryPlan
from marketsrecon.summary_store import SummaryWriter, VerifiedBatch


@dataclass(frozen=True, slots=True)
class FirmPageCheckpoint:
    """A verified firm page receipt and the absolute path of its Markdown page."""

    page: str
    firm_key: str
    receipt: Receipt
    page_path: Path

    @property
    def attempt_id(self) -> str:
        return self.receipt.details["attempt_id"]


@dataclass(frozen=True, slots=True)
class BinderCheckpoint:
    """A verified binder receipt and the absolute path of the Word binder."""

    receipt: Receipt
    binder: Path

    @property
    def attempt_id(self) -> str:
        return self.receipt.details["attempt_id"]


def verify_firm_pages(
    store: JobStore, plan: SummaryPlan, batch: VerifiedBatch, digests: dict[str, DigestCheckpoint], *,
    active: bool = False,
) -> dict[str, FirmPageCheckpoint]:
    """Verify every published firm page receipt, keyed by page name in plan order.

    Each receipt must match the plan, the current batch inputs, the digest
    receipts it consumed and its artifact hashes. With `active`, receipts
    another writer may still publish are skipped.
    """
    if not any(store.path("checkpoints/firm-pages").glob("*.json")):
        return {}
    raise NotImplementedError("Firm page receipt verification is not implemented yet")


def run_firm_page_stage(
    writer: SummaryWriter, plan: SummaryPlan, batch: VerifiedBatch, digests: dict[str, DigestCheckpoint],
    dispatch: SummaryDispatch, *, runner: Runner | None,
) -> dict[str, FirmPageCheckpoint]:
    """Reuse verified firm pages and write every other expected page in a new attempt.

    Requires the complete verified digest set. Returns every expected page's
    verified checkpoint in plan order.
    """
    raise NotImplementedError("The firm page stage is not implemented yet")


def verify_binder(
    store: JobStore, plan: SummaryPlan, batch: VerifiedBatch, pages: dict[str, FirmPageCheckpoint],
) -> BinderCheckpoint | None:
    """Verify the binder receipt against the plan, the firm page receipts and its artifacts."""
    if not store.path("checkpoints/binder.json").exists():
        return None
    raise NotImplementedError("Binder receipt verification is not implemented yet")


def run_binder_stage(
    writer: SummaryWriter, plan: SummaryPlan, batch: VerifiedBatch, pages: dict[str, FirmPageCheckpoint],
) -> BinderCheckpoint:
    """Reuse a verified binder or bind exactly the verified firm pages in a new attempt.

    Re-verifies the full expected digest and firm page receipt sets first
    and withholds the binder when any check fails.
    """
    raise NotImplementedError("The binder stage is not implemented yet")
