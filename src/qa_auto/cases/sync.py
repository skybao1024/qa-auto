from __future__ import annotations

import hashlib
import secrets
from collections import Counter
from typing import Literal

from qa_auto.cases.canonical import (
    canonical_json,
    content_fingerprint,
    normalize_text,
    remote_case_fingerprint,
)
from qa_auto.cases.models import (
    CaseSyncOperation,
    CaseSyncPreview,
    CaseSyncSummary,
    ConflictReason,
    ExternalCaseMapping,
    SyncAction,
    TestCase,
)
from qa_auto.pingcode.schemas import PingCodeTestCase
from qa_auto.storage.database import Database

LIVE_WRITE_CONTRACT_REASON = "LIVE_TESTHUB_CASE_WRITE_CONTRACT_UNVERIFIED"


def _digest(prefix: str, payload: object) -> str:
    value = hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()[:32]
    return f"{prefix}-{value}"


def _idempotency_key(project_id: str, library_id: str, case_id: str, case_hash: str) -> str:
    return _digest(
        "case-sync",
        {
            "project_id": project_id,
            "library_id": library_id,
            "local_case_id": case_id,
            "content_hash": case_hash,
        },
    )


def build_case_sync_preview(
    *,
    project_id: str,
    library_id: str,
    local_cases: list[TestCase],
    remote_cases: list[PingCodeTestCase],
    mappings: list[ExternalCaseMapping],
    contract_mode: Literal["live-unverified", "mock-contract"] = "live-unverified",
) -> CaseSyncPreview:
    local_ids = [item.local_case_id for item in local_cases]
    if len(set(local_ids)) != len(local_ids):
        raise ValueError("local_case_id must be unique")
    mapping_by_local = {item.local_case_id: item for item in mappings}
    if len(mapping_by_local) != len(mappings):
        raise ValueError("case mappings must be unique by local_case_id")
    remote_by_id = {item.id: item for item in remote_cases}
    if len(remote_by_id) != len(remote_cases):
        raise ValueError("PingCode case IDs must be unique")
    remote_by_title: dict[str, list[PingCodeTestCase]] = {}
    for remote_case in remote_cases:
        remote_by_title.setdefault(normalize_text(remote_case.title).casefold(), []).append(
            remote_case
        )

    operations: list[CaseSyncOperation] = []
    for local in sorted(local_cases, key=lambda item: item.local_case_id):
        local_hash = content_fingerprint(local)
        mapping = mapping_by_local.get(local.local_case_id)
        if mapping is None:
            title_matches = remote_by_title.get(normalize_text(local.title).casefold(), [])
            if title_matches:
                operations.append(
                    CaseSyncOperation(
                        action=SyncAction.CONFLICT,
                        local_case_id=local.local_case_id,
                        local_content_hash=local_hash,
                        pingcode_case_id=(title_matches[0].id if len(title_matches) == 1 else None),
                        conflict_reason=ConflictReason.UNMAPPED_TITLE_MATCH,
                    )
                )
            else:
                operations.append(
                    CaseSyncOperation(
                        action=SyncAction.CREATE,
                        local_case_id=local.local_case_id,
                        local_content_hash=local_hash,
                        idempotency_key=_idempotency_key(
                            project_id,
                            library_id,
                            local.local_case_id,
                            local_hash,
                        ),
                    )
                )
            continue

        remote = remote_by_id.get(mapping.pingcode_case_id)
        if remote is None:
            operations.append(
                CaseSyncOperation(
                    action=SyncAction.CONFLICT,
                    local_case_id=local.local_case_id,
                    local_content_hash=local_hash,
                    pingcode_case_id=mapping.pingcode_case_id,
                    conflict_reason=ConflictReason.REMOTE_CASE_MISSING,
                )
            )
            continue
        remote_hash = remote_case_fingerprint(remote)
        if mapping.last_synced_remote_hash is None:
            operations.append(
                CaseSyncOperation(
                    action=SyncAction.CONFLICT,
                    local_case_id=local.local_case_id,
                    local_content_hash=local_hash,
                    pingcode_case_id=remote.id,
                    remote_content_hash=remote_hash,
                    conflict_reason=ConflictReason.BASELINE_MISSING,
                )
            )
            continue
        local_changed = local_hash != mapping.last_synced_local_hash
        remote_changed = remote_hash != mapping.last_synced_remote_hash
        if local_changed and remote_changed:
            action = SyncAction.CONFLICT
            reason = ConflictReason.BOTH_CHANGED
        elif remote_changed:
            action = SyncAction.CONFLICT
            reason = ConflictReason.REMOTE_CHANGED
        elif local_changed:
            action = SyncAction.UPDATE
            reason = None
        else:
            action = SyncAction.SKIP
            reason = None
        operations.append(
            CaseSyncOperation(
                action=action,
                local_case_id=local.local_case_id,
                local_content_hash=local_hash,
                pingcode_case_id=remote.id,
                remote_content_hash=remote_hash,
                idempotency_key=(
                    _idempotency_key(
                        project_id,
                        library_id,
                        local.local_case_id,
                        local_hash,
                    )
                    if action is SyncAction.UPDATE
                    else None
                ),
                conflict_reason=reason,
            )
        )

    counts = Counter(item.action.value for item in operations)
    summary = CaseSyncSummary(
        create=counts[SyncAction.CREATE.value],
        update=counts[SyncAction.UPDATE.value],
        skip=counts[SyncAction.SKIP.value],
        conflict=counts[SyncAction.CONFLICT.value],
    )
    plan_payload = {
        "project_id": project_id,
        "library_id": library_id,
        "operations": [item.model_dump(mode="json") for item in operations],
        "summary": summary.model_dump(mode="json"),
    }
    apply_enabled = False
    disabled_reason = (
        LIVE_WRITE_CONTRACT_REASON
        if contract_mode == "live-unverified"
        else "MOCK_CONTRACT_PREVIEW_ONLY"
    )
    return CaseSyncPreview(
        preview_id=_digest("preview", plan_payload),
        confirmation_digest=_digest("confirm", plan_payload),
        project_id=project_id,
        library_id=library_id,
        contract_mode=contract_mode,
        operations=operations,
        summary=summary,
        apply_enabled=apply_enabled,
        disabled_reasons=[disabled_reason],
    )


class CaseSyncApplyDisabled(RuntimeError):
    pass


class DisabledCaseSyncAdapter:
    """Production boundary until the live TestHub write contract is verified."""

    def __init__(self, database: Database) -> None:
        self.database = database

    def apply(
        self,
        preview: CaseSyncPreview,
        *,
        confirmation_digest: str,
        actor: str = "local_operator",
    ) -> None:
        digest_matches = secrets.compare_digest(
            preview.confirmation_digest,
            confirmation_digest,
        )
        outcome = (
            "blocked_contract_unverified" if digest_matches else "blocked_confirmation_mismatch"
        )
        self.database.audit(
            trace_id=preview.preview_id,
            actor=actor,
            action="apply_case_sync",
            resource=f"{preview.project_id}/{preview.library_id}",
            outcome=outcome,
        )
        if not digest_matches:
            raise CaseSyncApplyDisabled("case sync confirmation digest does not match the preview")
        raise CaseSyncApplyDisabled(
            "live PingCode case sync is disabled until the write contract is verified"
        )
