import json
import subprocess
from dataclasses import replace

import pytest

from marketsrecon import batch_groups, batch_plan
from marketsrecon.batch_dispatch import GroupingAuthorization, read_calls
from marketsrecon.batch_plan import BatchError, FrozenFile, ModelSettings, build_units, freeze_manifest
from marketsrecon.batch_store import JobStore
from marketsrecon.recording import content_hash


NOTE = "Read the introduction and conclusion together."


def _inputs(tmp_path, labels=None):
    source_csv = tmp_path / "sources.csv"
    header = "firm,source,url,local_file"
    rows = []
    for index, title in enumerate(("Introduction", "Overview", "Conclusion")):
        path = tmp_path / f"note-{index}.md"
        path.write_text(f"Invented research for the {title.lower()} fixture.", encoding="utf-8")
        row = f"Sample Firm,{title},,{path.name}"
        if labels is not None:
            row += f",{labels[index]}"
        rows.append(row)
    if labels is not None:
        header += ",group"
    source_csv.write_text("\n".join((header, *rows)) + "\n", encoding="utf-8")
    notes = tmp_path / "group-notes.txt"
    notes.write_text(NOTE + "\n", encoding="utf-8")
    return JobStore(tmp_path / "job"), source_csv, notes


class _Resolver:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def __call__(self, command, prompt):
        self.calls.append((command, prompt))
        return subprocess.CompletedProcess(command, 0, stdout=self.response, stderr="")


def _response(first="sample-firm-conclusion", second="sample-firm-introduction", *, note=NOTE):
    return json.dumps({"groups": [{"source_ids": [first, second], "note": note}], "unmatched_notes": []})


def _authorization(request):
    return GroupingAuthorization(request.job_id, request.sha256)


def test_grouping_reserves_once_and_reuses_verified_receipt(tmp_path, monkeypatch):
    store, source_csv, notes = _inputs(tmp_path)
    resolver = _Resolver(_response())
    request = batch_groups.preview_grouping(store.root, source_csv, notes)
    settings = batch_plan.default_model_settings("grouper")
    assert request.settings == settings
    assert request.call_limit == 1
    assert not store.attempts()
    assert not read_calls(store)

    for authorization in (None, replace(_authorization(request), request_sha256="f" * 64)):
        with pytest.raises(BatchError, match="authorization"):
            batch_groups.resolve_grouping(store.root, request.sha256, authorization, runner=resolver)
    assert not resolver.calls

    def unexpected_default(*args):
        pytest.fail("group resolution re-evaluated its frozen defaults")

    monkeypatch.setattr(batch_groups, "default_model_settings", unexpected_default)
    approved = _authorization(request)
    binding = batch_groups.resolve_grouping(store.root, request.sha256, approved, runner=resolver)
    assert [group.source_ids for group in binding.groups] == [("sample-firm-introduction", "sample-firm-conclusion")]
    assert binding.warnings == ()
    assert [unit.source_ids for unit in build_units(request.manifest, binding)] == [
        ("sample-firm-introduction", "sample-firm-conclusion"), ("sample-firm-overview",),
    ]
    assert batch_groups.verify_grouping(store, request.manifest, request.notes, expected=binding) == binding
    assert batch_groups.resolve_grouping(store.root, request.sha256, approved, runner=resolver) == binding
    assert len(resolver.calls) == 1
    command, prompt = resolver.calls[0]
    assert settings.model in command
    assert NOTE in prompt
    assert prompt.index("sample-firm-introduction") < prompt.index("sample-firm-conclusion")
    (attempt,) = store.attempts()
    (call,) = read_calls(store)
    assert attempt.status == "completed"
    assert call.attempt_id == attempt.attempt_id
    assert call.stage == "group_resolver"
    assert call.status == "success"
    assert call.usage is None


@pytest.mark.parametrize(
    ("response", "labels", "message", "record_status"),
    [
        ("not JSON", None, "failed during its single attempt", "parse_error"),
        ('{"groups": []}', None, "failed during its single attempt", "parse_error"),
        (_response("sample-firm-introduction", "sample-firm-introduction"), None,
         "failed during its single attempt", "parse_error"),
        ('{"groups": [], "unmatched_notes": ["Pair the unseen sources."]}', None,
         "unmatched notes or dropped sources", "success"),
        (_response("sample-firm-introduction", "unknown-source"), None,
         "unmatched notes or dropped sources", "success"),
        ('{"groups": [], "unmatched_notes": []}', None,
         "did not account for every submitted instruction", "success"),
        (_response(note="Read the overview and introduction together."), None,
         "notes absent from the submitted instructions", "success"),
        (_response(), ("pair", "pair", ""), "memberships disagree", "success"),
    ],
)
def test_failed_grouping_keeps_attempt_and_never_retries(tmp_path, response, labels, message, record_status):
    store, source_csv, notes = _inputs(tmp_path, labels)
    resolver = _Resolver(response)
    request = batch_groups.preview_grouping(store.root, source_csv, notes)
    approved = _authorization(request)

    for _ in range(2):
        with pytest.raises(BatchError, match=message):
            batch_groups.resolve_grouping(store.root, request.sha256, approved, runner=resolver)
    assert len(resolver.calls) == 1
    assert [call.status for call in read_calls(store)] == [record_status]
    (attempt,) = store.attempts()
    assert attempt.status == "failed"
    receipt = store.read_receipt(
        f"grouping/receipts/{request.sha256}.json", kind="grouping", binding_sha256=request.sha256,
    )
    assert receipt.details["outcome"] == "failed"
    with pytest.raises(BatchError, match=message):
        batch_groups.verify_grouping(store, request.manifest, request.notes)


def test_grouping_rejects_a_response_that_omits_an_instruction(tmp_path, monkeypatch):
    store, source_csv, notes = _inputs(tmp_path)
    appendix = tmp_path / "appendix.md"
    appendix.write_text("An invented research appendix.", encoding="utf-8")
    with source_csv.open("a", encoding="utf-8") as handle:
        handle.write(f"Sample Firm,Appendix,,{appendix.name}\n")
    notes.write_text(NOTE + "\nPair the overview with the appendix.\n", encoding="utf-8")
    request = batch_groups.preview_grouping(store.root, source_csv, notes)
    approved = _authorization(request)
    resolver = _Resolver(_response())

    for _ in range(2):
        with pytest.raises(BatchError, match="did not account for every submitted instruction"):
            batch_groups.resolve_grouping(store.root, request.sha256, approved, runner=resolver)
    assert len(resolver.calls) == 1
    assert [attempt.status for attempt in store.attempts()] == ["failed"]

    # Verify that a receipt sealed without the coverage check cannot be reused.
    unchecked = JobStore(tmp_path / "unchecked-job")
    prior = batch_groups.preview_grouping(unchecked.root, source_csv, notes)
    with monkeypatch.context() as patch:
        patch.setattr(batch_groups, "_verify_note_coverage", lambda *args: None)
        batch_groups.resolve_grouping(unchecked.root, prior.sha256, _authorization(prior), runner=resolver)
    with pytest.raises(BatchError, match="did not account for every submitted instruction"):
        batch_groups.verify_grouping(unchecked, prior.manifest, prior.notes)


def test_grouping_stops_for_missing_stale_or_incomplete_resolution(tmp_path):
    store, source_csv, notes = _inputs(tmp_path)
    resolver = _Resolver(_response())
    manifest = freeze_manifest(source_csv)
    with pytest.raises(BatchError, match="Missing frozen group resolution request"):
        batch_groups.verify_grouping(store, manifest, FrozenFile.capture(notes))

    request = batch_groups.preview_grouping(store.root, source_csv, notes)
    with pytest.raises(BatchError, match="Missing group resolution attempt"):
        batch_groups.verify_grouping(store, manifest, request.notes)
    changed_note = "Read the conclusion together with the introduction."
    notes.write_text(changed_note + "\n", encoding="utf-8")
    with pytest.raises(BatchError, match="Cannot verify frozen group notes"):
        batch_groups.resolve_grouping(store.root, request.sha256, _authorization(request), runner=resolver)
    with pytest.raises(BatchError, match="Stale group resolution request"):
        batch_groups.verify_grouping(store, manifest, FrozenFile.capture(notes))
    assert not resolver.calls

    current = batch_groups.preview_grouping(store.root, source_csv, notes)
    resolver.response = _response(note=changed_note)
    batch_groups.resolve_grouping(store.root, current.sha256, _authorization(current), runner=resolver)
    store.path(f"grouping/receipts/{current.sha256}.json").unlink()
    with pytest.raises(BatchError, match="Finalized group resolution receipt is missing"):
        batch_groups.resolve_grouping(store.root, current.sha256, _authorization(current), runner=resolver)
    assert len(resolver.calls) == 1


def test_grouping_receipt_groups_are_checked_against_the_recorded_response(tmp_path):
    store, source_csv, notes = _inputs(tmp_path, ("paired", "", "paired"))
    request = batch_groups.preview_grouping(store.root, source_csv, notes)
    resolver = _Resolver(_response())
    batch_groups.resolve_grouping(store.root, request.sha256, _authorization(request), runner=resolver)
    relative = f"grouping/receipts/{request.sha256}.json"
    with store.writer() as writer:
        payload = writer.read_record(relative)
        payload["details"]["groups"][0]["source_ids"][1] = "sample-firm-overview"
        writer.write_record(relative, payload)
        writer.write_record(f"grouping/finalized/{request.sha256}.json", {"receipt_sha256": content_hash(payload)})
    with pytest.raises(BatchError, match="disagrees with its recorded response"):
        batch_groups.verify_grouping(store, request.manifest, request.notes)


def test_replacement_grouping_request_preserves_prior_reservation(tmp_path):
    store, source_csv, notes = _inputs(tmp_path)
    resolver = _Resolver(_response())
    first = batch_groups.preview_grouping(store.root, source_csv, notes)
    batch_groups.resolve_grouping(store.root, first.sha256, _authorization(first), runner=resolver)
    replacement = batch_groups.preview_grouping(
        store.root, source_csv, notes, settings=ModelSettings("codex", "gpt-6-luna", "low"),
    )
    assert replacement.sha256 != first.sha256
    with pytest.raises(BatchError, match="request hash is stale"):
        batch_groups.resolve_grouping(store.root, first.sha256, _authorization(first), runner=resolver)
    batch_groups.resolve_grouping(store.root, replacement.sha256, _authorization(replacement), runner=resolver)
    assert {call.binding_sha256 for call in read_calls(store)} == {first.sha256, replacement.sha256}
    assert len(resolver.calls) == 2


def test_group_label_cannot_collide_with_a_standalone_source(tmp_path):
    _, source_csv, _ = _inputs(tmp_path, ("sample-firm-overview", "", "sample-firm-overview"))
    with pytest.raises(BatchError, match="conflicts with a standalone source"):
        build_units(freeze_manifest(source_csv))
