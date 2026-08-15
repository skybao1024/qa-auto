from __future__ import annotations

from abc import ABC, abstractmethod

from qa_auto.defects.models import (
    DefectDraft,
    DefectPublishResult,
    DefectPublishState,
)
from qa_auto.storage.database import Database


class DefectPublishAdapter(ABC):
    @abstractmethod
    def publish(self, draft: DefectDraft, *, trace_id: str) -> DefectPublishResult: ...


class DisabledPingCodeDefectPublisher(DefectPublishAdapter):
    """Records a local draft and never performs network I/O."""

    def __init__(self, database: Database) -> None:
        self.database = database

    def publish(self, draft: DefectDraft, *, trace_id: str) -> DefectPublishResult:
        created, existing = self.database.record_defect_draft(draft, status="disabled")
        self.database.audit(
            trace_id=trace_id,
            actor="local_tester",
            action="create_defect_from_failure",
            resource=draft.draft_id,
            outcome="disabled" if created else "duplicate_disabled",
        )
        return DefectPublishResult(
            draft_id=draft.draft_id,
            state=DefectPublishState.DISABLED,
            duplicate=not created,
            matched_source_run_id=existing.source_run_id if existing is not None else None,
            reasons=draft.disabled_reasons,
        )


class MockPingCodeDefectPublisher(DefectPublishAdapter):
    """In-memory Phase 4 contract adapter; it never performs network I/O."""

    def __init__(self) -> None:
        self.requests: list[DefectDraft] = []

    def publish(self, draft: DefectDraft, *, trace_id: str) -> DefectPublishResult:
        del trace_id
        duplicate = any(item.idempotency_key == draft.idempotency_key for item in self.requests)
        if not duplicate:
            self.requests.append(draft)
        return DefectPublishResult(
            draft_id=draft.draft_id,
            state=DefectPublishState.MOCK,
            duplicate=duplicate,
            reasons=("mock contract only; no PingCode request was sent",),
            remote_work_item_id=f"mock-bug-{draft.draft_id}",
        )
