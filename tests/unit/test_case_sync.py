from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from qa_auto.cases.canonical import content_fingerprint, remote_case_fingerprint
from qa_auto.cases.models import (
    CaseSyncPreview,
    ConflictReason,
    ExternalCaseMapping,
    SyncAction,
)
from qa_auto.cases.models import TestCase as CaseModel
from qa_auto.cases.sync import (
    CaseSyncApplyDisabled,
    DisabledCaseSyncAdapter,
    build_case_sync_preview,
)
from qa_auto.pingcode.schemas import PingCodeTestCase
from qa_auto.storage.database import Database


def local_case(*, title: str = "Login succeeds") -> CaseModel:
    return CaseModel.model_validate(
        {
            "local_case_id": "case-login-001",
            "source_refs": [{"type": "pingcode_work_item", "id": "SCO-735"}],
            "title": title,
            "priority": "P1",
            "test_type": "web",
            "preconditions": ["A test account exists"],
            "steps": [{"action": "Sign in", "expected": "Dashboard appears"}],
            "tags": ["smoke"],
            "automation": {"status": "candidate", "framework": "playwright"},
            "unknowns": [],
        }
    )


def remote_case(*, title: str = "Login succeeds", case_id: str = "a" * 24) -> PingCodeTestCase:
    return PingCodeTestCase.model_validate(
        {
            "id": case_id,
            "identifier": "CSK-1",
            "title": title,
            "library": {"id": "library-1", "name": "Library"},
            "level": "P1",
            "suite": {"id": "suite-1", "name": "Auth"},
            "type": {"id": "type-1", "name": "Functional"},
            "description": "Login coverage",
            "precondition": "A test account exists",
            "steps": [{"description": "Sign in", "expected_value": "Dashboard appears"}],
            "properties": {},
            "updated_at": 1,
        }
    )


def mapping(local: CaseModel, remote: PingCodeTestCase) -> ExternalCaseMapping:
    return ExternalCaseMapping(
        project_id="project-1",
        library_id="library-1",
        local_case_id=local.local_case_id,
        pingcode_case_id=remote.id,
        last_synced_local_hash=content_fingerprint(local),
        last_synced_remote_hash=remote_case_fingerprint(remote),
        remote_updated_at="1",
    )


def preview(
    local: CaseModel,
    remote: PingCodeTestCase | None = None,
    case_mapping: ExternalCaseMapping | None = None,
) -> CaseSyncPreview:
    return build_case_sync_preview(
        project_id="project-1",
        library_id="library-1",
        local_cases=[local],
        remote_cases=[remote] if remote else [],
        mappings=[case_mapping] if case_mapping else [],
    )


def test_new_case_preview_is_deterministic_create_and_live_apply_is_disabled() -> None:
    case = local_case()

    first = preview(case)
    second = preview(case)

    assert first == second
    assert first.summary.model_dump() == {"create": 1, "update": 0, "skip": 0, "conflict": 0}
    assert first.operations[0].action is SyncAction.CREATE
    assert first.operations[0].idempotency_key
    assert first.apply_enabled is False
    assert first.disabled_reasons == ["LIVE_TESTHUB_CASE_WRITE_CONTRACT_UNVERIFIED"]


def test_mock_contract_preview_is_explicitly_non_applicable() -> None:
    result = build_case_sync_preview(
        project_id="project-1",
        library_id="library-1",
        local_cases=[local_case()],
        remote_cases=[],
        mappings=[],
        contract_mode="mock-contract",
    )

    assert result.apply_enabled is False
    assert result.disabled_reasons == ["MOCK_CONTRACT_PREVIEW_ONLY"]


def test_repeat_sync_preview_skips_when_both_sides_match_baseline() -> None:
    local = local_case()
    remote = remote_case()

    result = preview(local, remote, mapping(local, remote))

    assert result.operations[0].action is SyncAction.SKIP
    assert result.summary.skip == 1


def test_local_change_previews_update_when_remote_is_unchanged() -> None:
    original = local_case()
    changed = local_case(title="Login succeeds with valid credentials")
    remote = remote_case()

    result = preview(changed, remote, mapping(original, remote))

    assert result.operations[0].action is SyncAction.UPDATE
    assert result.operations[0].idempotency_key


@pytest.mark.parametrize(
    ("local_changed", "reason"),
    [
        (False, ConflictReason.REMOTE_CHANGED),
        (True, ConflictReason.BOTH_CHANGED),
    ],
)
def test_remote_change_is_a_conflict(
    local_changed: bool,
    reason: ConflictReason,
) -> None:
    original_local = local_case()
    original_remote = remote_case()
    current_local = local_case(title="Updated locally") if local_changed else original_local
    current_remote = remote_case(title="Updated remotely")

    result = preview(current_local, current_remote, mapping(original_local, original_remote))

    assert result.operations[0].action is SyncAction.CONFLICT
    assert result.operations[0].conflict_reason is reason


def test_missing_remote_baseline_or_remote_case_is_a_conflict() -> None:
    local = local_case()
    remote = remote_case()
    no_baseline = mapping(local, remote).model_copy(update={"last_synced_remote_hash": None})

    baseline_result = preview(local, remote, no_baseline)
    missing_result = preview(local, None, mapping(local, remote))

    assert baseline_result.operations[0].conflict_reason is ConflictReason.BASELINE_MISSING
    assert missing_result.operations[0].conflict_reason is ConflictReason.REMOTE_CASE_MISSING


def test_unmapped_matching_remote_title_blocks_duplicate_creation() -> None:
    result = preview(local_case(), remote_case())

    assert result.operations[0].action is SyncAction.CONFLICT
    assert result.operations[0].conflict_reason is ConflictReason.UNMAPPED_TITLE_MATCH


def test_disabled_adapter_audits_but_never_calls_remote(tmp_path: Path) -> None:
    database = Database(tmp_path / "state.db")
    database.initialize()
    sync_preview = preview(local_case())
    adapter = DisabledCaseSyncAdapter(database)

    with pytest.raises(CaseSyncApplyDisabled, match="confirmation"):
        adapter.apply(sync_preview, confirmation_digest="confirm-" + "0" * 32)
    with pytest.raises(CaseSyncApplyDisabled, match="write contract"):
        adapter.apply(
            sync_preview,
            confirmation_digest=sync_preview.confirmation_digest,
        )

    with database.connect() as connection:
        outcomes = [row["outcome"] for row in connection.execute("SELECT * FROM audit_events")]
    assert outcomes == ["blocked_confirmation_mismatch", "blocked_contract_unverified"]


def test_sqlite_mapping_and_partial_operation_records_are_resumable(tmp_path: Path) -> None:
    database = Database(tmp_path / "state.db")
    database.initialize()
    local = local_case()
    remote = remote_case()
    case_mapping = mapping(local, remote).model_copy(update={"updated_at": datetime.now(UTC)})
    database.save_case_mapping(case_mapping)
    database.record_sync_operation(
        preview_id="preview-" + "a" * 32,
        local_case_id=local.local_case_id,
        action=SyncAction.UPDATE,
        request_payload={"local_case_id": local.local_case_id, "hash": content_fingerprint(local)},
        status="pending",
        idempotency_key="case-sync-key",
    )
    database.record_sync_operation(
        preview_id="preview-" + "a" * 32,
        local_case_id=local.local_case_id,
        action=SyncAction.UPDATE,
        request_payload={"local_case_id": local.local_case_id, "hash": content_fingerprint(local)},
        status="failed",
        idempotency_key="case-sync-key",
        error_code="REMOTE_ERROR",
    )
    with pytest.raises(ValueError, match="cannot change"):
        database.record_sync_operation(
            preview_id="preview-" + "a" * 32,
            local_case_id=local.local_case_id,
            action=SyncAction.UPDATE,
            request_payload={"local_case_id": "different"},
            status="failed",
            idempotency_key="case-sync-key",
        )

    loaded = database.get_case_mapping("project-1", "library-1", local.local_case_id)
    records = database.list_sync_operations("preview-" + "a" * 32)

    assert loaded == case_mapping
    assert database.list_case_mappings("project-1", "library-1") == [case_mapping]
    assert records[0].status == "failed"
    assert records[0].idempotency_key == "case-sync-key"
    assert records[0].error_code == "REMOTE_ERROR"
