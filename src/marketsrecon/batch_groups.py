"""Freeze, authorize, and verify the separate group-notes resolution."""
from __future__ import annotations

import hashlib
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from marketsrecon import run
from marketsrecon.batch_dispatch import (
    BatchDispatch, CallRecord, GroupingAuthorization, read_calls, verify_call_record,
)
from marketsrecon.batch_plan import (
    BatchError,
    FrozenFile,
    FrozenManifest,
    GroupBinding,
    ModelSettings,
    ResolvedGroup,
    build_units,
    check_stage_models,
    default_model_settings,
    file_sha256,
    freeze_manifest,
)
from marketsrecon.batch_store import AttemptRecord, JobStore, JobWriter, Receipt
from marketsrecon.recording import RecordingContext, content_hash, jsonable
from marketsrecon.resources import PACKAGE_ROOT


_CURRENT_REQUEST = "grouping/current.json"
_RESOLVER_FILES = (
    "batch_dispatch.py", "batch_groups.py", "batch_plan.py", "batch_store.py",
    "engine_settings.py", "ingest.py", "llm.py", "recording.py", "run.py",
)


def _resolver_hashes() -> tuple[tuple[str, str], ...]:
    try:
        paths = [*(PACKAGE_ROOT / name for name in _RESOLVER_FILES), run.GROUPS_PROMPT]
        return tuple((path.relative_to(PACKAGE_ROOT).as_posix(), file_sha256(path)) for path in paths)
    except (OSError, ValueError) as exc:
        raise BatchError("Cannot capture group resolver code and prompt") from exc


def _read_notes(notes: FrozenFile) -> str:
    try:
        if notes.path.resolve(strict=True) != notes.path:
            raise ValueError
        data = notes.path.read_bytes()
        if len(data) != notes.size or hashlib.sha256(data).hexdigest() != notes.sha256:
            raise ValueError
        text = data.decode("utf-8")
    except (OSError, ValueError) as exc:
        raise BatchError("Cannot verify frozen group notes") from exc
    if not text.strip():
        raise BatchError("Group notes are empty")
    return text


@dataclass(frozen=True, slots=True)
class GroupingRequest:
    schema_version: int
    job_id: str
    manifest: FrozenManifest
    notes: FrozenFile
    inputs_sha256: str
    settings: ModelSettings
    implementation: tuple[tuple[str, str], ...]
    call_limit: int

    @property
    def sha256(self) -> str:
        return content_hash(self)

    @classmethod
    def from_payload(cls, payload: dict) -> GroupingRequest:
        try:
            request = cls(**{
                **payload,
                "manifest": FrozenManifest.from_payload(payload["manifest"]),
                "notes": FrozenFile.from_payload(payload["notes"]),
                "settings": ModelSettings(**payload["settings"]),
                "implementation": tuple(tuple(entry) for entry in payload["implementation"]),
            })
            if request.sha256 != content_hash(payload):
                raise ValueError
            return request
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise BatchError("Invalid frozen group resolution request") from exc

    def verify(self) -> str:
        if type(self.schema_version) is not int or self.schema_version != 1:
            raise BatchError("Unsupported group resolution request version")
        if type(self.call_limit) is not int or self.call_limit != 1:
            raise BatchError("Group resolution request must allow exactly one call")
        self.settings.verify()
        # Group resolution runs through the subscription CLIs.
        check_stage_models({"grouper": self.settings}, None)
        if self.implementation != _resolver_hashes():
            raise BatchError("Frozen group resolver code or prompt changed")
        self.manifest.verify()
        inputs = run.group_resolver_inputs([source.engine_source() for source in self.manifest.sources])
        if self.inputs_sha256 != content_hash(inputs):
            raise BatchError("Frozen group resolver fields changed")
        return _read_notes(self.notes)


def _request_path(sha256: str) -> str:
    if not isinstance(sha256, str) or len(sha256) != 64 or any(char not in "0123456789abcdef" for char in sha256):
        raise BatchError("Invalid group resolution request hash")
    return f"grouping/requests/{sha256}.json"


def _receipt_path(request: GroupingRequest) -> str:
    return f"grouping/receipts/{request.sha256}.json"


def _finalization_path(request: GroupingRequest) -> str:
    return f"grouping/finalized/{request.sha256}.json"


def read_grouping_request(store: JobStore, *, missing_ok: bool = False) -> GroupingRequest | None:
    """Read the selected immutable request for the job."""
    current = store.read_record(_CURRENT_REQUEST, missing_ok=True)
    if current is None:
        if missing_ok:
            return None
        raise BatchError("Missing frozen group resolution request")
    if set(current) != {"request_sha256"}:
        raise BatchError("Invalid current group resolution request")
    sha256 = current["request_sha256"]
    request = GroupingRequest.from_payload(store.read_record(_request_path(sha256)))
    if request.sha256 != sha256 or request.job_id != store.read_state().job_id:
        raise BatchError("Group resolution request does not belong to this job")
    return request


def preview_grouping(
    job_dir: str | Path, source_csv: str | Path, notes_path: str | Path, *,
    settings: ModelSettings | None = None,
) -> GroupingRequest:
    """Freeze an offline request and return the hash the owner must authorize."""
    manifest = freeze_manifest(source_csv)
    notes = FrozenFile.capture(notes_path)
    effective = settings if settings is not None else default_model_settings("grouper")
    sources = [source.engine_source() for source in manifest.sources]
    with JobStore(job_dir).writer() as writer:
        state = writer.initialize()
        request = GroupingRequest(
            1, state.job_id, manifest, notes, content_hash(run.group_resolver_inputs(sources)),
            effective, _resolver_hashes(), 1,
        )
        request.verify()
        if writer.read_plan(missing_ok=True) is not None:
            if request != read_grouping_request(writer):
                raise BatchError("Cannot change grouping after freezing the batch plan")
            return request
        writer.seal_record(_request_path(request.sha256), request)
        writer.write_record(_CURRENT_REQUEST, {"request_sha256": request.sha256})
        return request


def _verify_model_request(
    request: GroupingRequest, notes_text: str, attempt_id: str, record: dict,
) -> None:
    sources = [source.engine_source() for source in request.manifest.sources]
    configuration = {
        **jsonable(request.settings), "max_repair_attempts": 0,
        "rate_limit_retries": 1, "rate_limit_restarts": False,
    }
    expected = {
        "stage": "group_resolver",
        "run_id": attempt_id,
        "invocation_id": attempt_id,
        "source_id": None,
        "chunk_id": None,
        "upstream_lineage": [source.source_id for source in sources],
        "inputs": run.group_resolver_inputs(sources),
        "inputs_hash": request.inputs_sha256,
        "template_variables": {"group_notes": notes_text},
        "template_variables_hash": content_hash({"group_notes": notes_text}),
        "prompt_file_hash": dict(request.implementation)[run.GROUPS_PROMPT.relative_to(PACKAGE_ROOT).as_posix()],
        "configuration": configuration,
        "configuration_hash": content_hash(configuration),
        "input_file_hashes": {
            str(request.manifest.source_csv.path): request.manifest.source_csv.sha256,
            str(request.notes.path): request.notes.sha256,
        },
    }
    if any(key not in record or record[key] != value for key, value in expected.items()):
        raise BatchError("Model attempt does not match the frozen group resolution request")


def _ordered_groups(manifest: FrozenManifest, groups: list[dict[str, object]]) -> tuple[ResolvedGroup, ...]:
    positions = {source.source_id: index for index, source in enumerate(manifest.sources)}
    ordered = (
        ResolvedGroup(group["group_id"], tuple(sorted(group["source_ids"], key=positions.__getitem__)), group["note"])
        for group in groups
    )
    return tuple(sorted(ordered, key=lambda group: positions[group.source_ids[0]]))


def _verify_note_coverage(notes_text: str, groups: tuple[ResolvedGroup, ...], warnings: list[str]) -> None:
    if warnings:
        raise BatchError("Group resolution has unmatched notes or dropped sources")
    submitted = Counter(line.strip() for line in notes_text.splitlines() if line.strip())
    resolved = Counter(group.note.strip() for group in groups)
    if resolved - submitted:
        raise BatchError("Group resolution returned notes absent from the submitted instructions")
    if submitted - resolved or not groups:
        raise BatchError("Group resolution did not account for every submitted instruction")


def _grouping_attempt(store: JobStore, request: GroupingRequest) -> AttemptRecord | None:
    attempts = [attempt for attempt in store.attempts()
                if attempt.stage == "grouping" and attempt.binding_sha256 == request.sha256]
    if len(attempts) > 1 or (attempts and attempts[0].unit_id is not None):
        raise BatchError("Invalid group resolution attempt set")
    return attempts[0] if attempts else None


def _grouping_call(store: JobStore, request: GroupingRequest, attempt: AttemptRecord) -> CallRecord | None:
    calls = [call for call in read_calls(store) if call.binding_sha256 == request.sha256]
    if not calls:
        return None
    if (len(calls) != 1 or calls[0].attempt_id != attempt.attempt_id
            or calls[0].scope != "grouping" or calls[0].stage != "group_resolver"
            or calls[0].record_dir != f"grouping/model-records/{attempt.attempt_id}"):
        raise BatchError("Group resolution does not have exactly one matching reservation")
    return calls[0]


def _grouping_artifacts(
    request: GroupingRequest, attempt: AttemptRecord, call: CallRecord | None,
) -> tuple[str, ...]:
    required = (_request_path(request.sha256), f"attempts/{attempt.attempt_id}.json")
    return (*required, call.record_path) if call is not None and call.record_path is not None else required


def _read_grouping_receipt(
    store: JobStore, request: GroupingRequest, attempt: AttemptRecord, call: CallRecord | None,
    *, require_finalized: bool = False,
) -> Receipt | None:
    required = _grouping_artifacts(request, attempt, call)
    receipt = store.read_receipt(
        _receipt_path(request), kind="grouping", binding_sha256=request.sha256, required=required,
        missing_ok=True,
    )
    # The finalization record distinguishes interrupted publication from later loss.
    finalized = store.read_record(_finalization_path(request), missing_ok=True)
    if finalized is not None and (receipt is None or finalized != {"receipt_sha256": receipt.sha256}):
        raise BatchError("Finalized group resolution receipt is missing or changed")
    if receipt is None or (require_finalized and finalized is None):
        return None
    if (set(receipt.details) != {"attempt_id", "outcome", "groups", "warnings"}
            or receipt.details["attempt_id"] != attempt.attempt_id
            or receipt.details["outcome"] != attempt.status
            or {artifact.path for artifact in receipt.artifacts} != set(required)):
        raise BatchError("Group resolution receipt does not match its attempt")
    return receipt


def _recorded_groups(
    store: JobStore, request: GroupingRequest, notes_text: str, call: CallRecord | None,
) -> tuple[tuple[ResolvedGroup, ...], list[str]]:
    if call is None or call.status != "success" or call.record_path is None:
        raise BatchError("Group resolution attempt lacks a successful model record")
    model_record = verify_call_record(store, call)
    try:
        _verify_model_request(request, notes_text, call.attempt_id, model_record)
        parsed = run.parse_batch_groups(model_record["response_text"])
        if model_record["parsed_payload"] != jsonable(parsed):
            raise ValueError
        groups, warnings = run.group_resolution(parsed, {source.source_id for source in request.manifest.sources})
        return _ordered_groups(request.manifest, groups), warnings
    except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
        raise BatchError("Cannot verify model attempt for group resolution") from exc


def _validate_groups(
    request: GroupingRequest, notes_text: str, groups: tuple[ResolvedGroup, ...], warnings: list[str],
) -> None:
    _verify_note_coverage(notes_text, groups, warnings)
    build_units(request.manifest, GroupBinding(request.notes, request.sha256, "", groups))


def _binding(
    store: JobStore, request: GroupingRequest, notes_text: str, attempt: AttemptRecord,
    call: CallRecord | None, receipt: Receipt,
) -> GroupBinding:
    if attempt.status != "completed":
        raise BatchError(attempt.error or "Group resolution failed")
    groups, warnings = _recorded_groups(store, request, notes_text, call)
    _validate_groups(request, notes_text, groups, warnings)
    if receipt.details["groups"] != jsonable(groups) or receipt.details["warnings"] != warnings:
        raise BatchError("Group resolution receipt disagrees with its recorded response")
    return GroupBinding(request.notes, request.sha256, receipt.sha256, groups, tuple(warnings))


def verify_grouping(
    store: JobStore, manifest: FrozenManifest, notes: FrozenFile, *, expected: GroupBinding | None = None,
) -> GroupBinding:
    """Load the current exact-request receipt and recheck its recorded response."""
    request = read_grouping_request(store)
    if request.manifest != manifest or request.notes != notes:
        raise BatchError("Stale group resolution request for this manifest or notes")
    if expected is not None and request.sha256 != expected.request_sha256:
        raise BatchError("Frozen plan does not match the group resolution request")
    notes_text = request.verify()
    attempt = _grouping_attempt(store, request)
    if attempt is None:
        raise BatchError("Missing group resolution attempt")
    call = _grouping_call(store, request, attempt)
    receipt = _read_grouping_receipt(store, request, attempt, call, require_finalized=True)
    if receipt is None:
        raise BatchError("Group resolution is incomplete or missing its receipt")
    binding = _binding(store, request, notes_text, attempt, call, receipt)
    if expected is not None and binding != expected:
        raise BatchError("Frozen plan does not match the group resolution receipt")
    return binding


def _seal_outcome(
    writer: JobWriter, request: GroupingRequest, attempt: AttemptRecord,
    call: CallRecord | None, groups: tuple[ResolvedGroup, ...], warnings: list[str],
) -> Receipt:
    receipt = writer.seal_receipt(
        _receipt_path(request), kind="grouping", binding_sha256=request.sha256,
        artifacts=_grouping_artifacts(request, attempt, call),
        details={"attempt_id": attempt.attempt_id, "outcome": attempt.status, "groups": groups, "warnings": warnings},
    )
    writer.seal_record(_finalization_path(request), {"receipt_sha256": receipt.sha256})
    return receipt


def _complete_resolution(
    writer: JobWriter, request: GroupingRequest, notes_text: str, attempt: AttemptRecord, call: CallRecord | None,
) -> GroupBinding:
    groups, warnings = _recorded_groups(writer, request, notes_text, call)
    try:
        _validate_groups(request, notes_text, groups, warnings)
    except BatchError as exc:
        if attempt.status == "running":
            finished = writer.finish_attempt(attempt.attempt_id, "failed", error=str(exc))
            _seal_outcome(writer, request, finished, call, groups, warnings)
        raise
    if attempt.status == "running":
        attempt = writer.finish_attempt(attempt.attempt_id, "completed")
    receipt = _seal_outcome(writer, request, attempt, call, groups, warnings)
    return GroupBinding(request.notes, request.sha256, receipt.sha256, groups, tuple(warnings))


def resolve_grouping(
    job_dir: str | Path, request_sha256: str, authorization: GroupingAuthorization | None, *, runner=None,
) -> GroupBinding:
    """Dispatch the approved request once and seal its outcome under the job lock."""
    with JobStore(job_dir).writer() as writer:
        request = read_grouping_request(writer)
        if request.sha256 != request_sha256:
            raise BatchError("Group resolution request hash is stale")
        notes_text = request.verify()
        dispatch = BatchDispatch.for_grouping(writer, request.sha256, request.settings, authorization)
        attempt = _grouping_attempt(writer, request)
        frozen = writer.read_plan(missing_ok=True)
        if attempt is not None:
            call = _grouping_call(writer, request, attempt)
            receipt = _read_grouping_receipt(writer, request, attempt, call, require_finalized=frozen is not None)
            if receipt is not None:
                binding = _binding(writer, request, notes_text, attempt, call, receipt)
                writer.seal_record(_finalization_path(request), {"receipt_sha256": receipt.sha256})
                return binding
            if frozen is not None:
                raise BatchError("Frozen plan is missing its group resolution receipt")
            if attempt.status in {"running", "completed"} and call is not None and call.status == "success":
                return _complete_resolution(writer, request, notes_text, attempt, call)
            raise BatchError(attempt.error or "Group resolution is incomplete or missing its receipt")
        if any(writer.path(path).exists() for path in (_receipt_path(request), _finalization_path(request))):
            raise BatchError("Missing group resolution attempt for a published outcome")
        if frozen is not None:
            raise BatchError("Cannot resolve groups after freezing the batch plan")

        attempt = writer.begin_attempt("grouping", request.sha256)
        context = RecordingContext(
            attempt.attempt_id, writer.path(f"grouping/model-records/{attempt.attempt_id}"), "group_resolver",
            input_files=(request.manifest.source_csv.path, request.notes.path), invocation_id=attempt.attempt_id,
        )

        def verify_request(record: dict) -> None:
            request.verify()
            _verify_model_request(request, notes_text, attempt.attempt_id, record)

        try:
            run._resolve_groups(
                [source.engine_source() for source in request.manifest.sources], notes_text,
                engine=request.settings.engine, model=request.settings.model, effort=request.settings.effort,
                runner=runner, context=dispatch.bind(attempt, context, verify_request=verify_request), batch_mode=True,
            )
        except (Exception, KeyboardInterrupt, SystemExit) as exc:
            call = _grouping_call(writer, request, attempt)
            if call is not None and call.status == "success":
                # A saved success can be verified and published on the next resolve.
                raise
            interrupted = isinstance(exc, (InterruptedError, KeyboardInterrupt, SystemExit))
            error = str(exc) if isinstance(exc, BatchError) else "Group resolution failed during its single attempt"
            finished = writer.finish_attempt(attempt.attempt_id, "interrupted" if interrupted else "failed", error=error)
            _seal_outcome(writer, request, finished, call, (), [])
            if interrupted or isinstance(exc, BatchError):
                raise
            raise BatchError(error) from exc
        return _complete_resolution(writer, request, notes_text, attempt, _grouping_call(writer, request, attempt))
