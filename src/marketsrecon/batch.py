"""Operator and worker entry points for persisted batches."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from marketsrecon.batch_plan import (
    DEFAULT_OUTPUTS,
    BatchPlan,
    ExtractionSettings,
    build_plan,
    freeze_manifest,
)
from marketsrecon.batch_store import AttemptRecord, JobState, JobStore


@dataclass(frozen=True, slots=True)
class BatchStatus:
    state: JobState
    plan: BatchPlan | None
    attempts: tuple[AttemptRecord, ...]


def plan(
    source_csv: str | Path, job_dir: str | Path, *,
    settings: ExtractionSettings | None = None, outputs: tuple[str, ...] = DEFAULT_OUTPUTS,
) -> BatchPlan:
    """Validate the inputs and persist an offline plan for the job."""
    store = JobStore(job_dir)
    manifest = freeze_manifest(source_csv)
    with store.writer() as writer:
        state = writer.initialize()
        frozen = build_plan(state.job_id, manifest, settings=settings, outputs=outputs)
        return writer.freeze_plan(frozen)


def status(job_dir: str | Path) -> BatchStatus:
    """Read the private job records without dispatching model calls."""
    store = JobStore(job_dir)
    return BatchStatus(store.read_state(), store.read_plan(missing_ok=True), store.attempts())
