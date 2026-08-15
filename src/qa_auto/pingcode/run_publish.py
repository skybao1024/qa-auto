from __future__ import annotations

from abc import ABC, abstractmethod
from enum import StrEnum
from pathlib import PurePosixPath

from pydantic import BaseModel, ConfigDict, Field, field_validator

from qa_auto.domain.runs import CaseStatus, TestRun
from qa_auto.storage.database import Database


class PublishState(StrEnum):
    DISABLED = "disabled"
    MOCK = "mock"
    PUBLISHED = "published"
    PARTIAL_SYNC = "partial_sync"


class TestPlanContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    project_id: str = Field(min_length=1, max_length=255)
    test_library_id: str = Field(min_length=1, max_length=255)
    local_run_id: str = Field(min_length=8, max_length=128)
    confirmed_case_ids: tuple[str, ...]
    name: str = Field(min_length=1, max_length=255)


class CaseResultContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    local_case_id: str = Field(min_length=1, max_length=255)
    source_status: CaseStatus
    duration_ms: int = Field(ge=0)
    failure_summary: str | None = Field(default=None, max_length=4000)
    pingcode_case_id: str | None = Field(default=None, max_length=255)
    pingcode_status_id: str | None = Field(default=None, max_length=255)


class AttachmentContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    relative_path: str = Field(min_length=1, max_length=1024)
    checksum_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(ge=0)
    media_type: str | None = Field(default=None, max_length=255)

    @field_validator("relative_path")
    @classmethod
    def safe_path(cls, value: str) -> str:
        path = PurePosixPath(value)
        if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
            raise ValueError("attachment contract paths must be safe and relative")
        return path.as_posix()


class RunPublishEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str = Field(min_length=8, max_length=128)
    project_id: str = Field(min_length=1, max_length=255)
    test_library_id: str | None = Field(default=None, max_length=255)
    plan: TestPlanContract | None = None
    results: tuple[CaseResultContract, ...]
    attachments: tuple[AttachmentContract, ...] = ()
    confirmation_digest: str = Field(pattern=r"^[0-9a-f]{64}$")

    @classmethod
    def from_run(
        cls,
        run: TestRun,
        *,
        project_id: str,
        test_library_id: str | None,
        confirmation_digest: str,
    ) -> RunPublishEnvelope:
        return cls(
            run_id=run.run_id,
            project_id=project_id,
            test_library_id=test_library_id,
            results=tuple(
                CaseResultContract(
                    local_case_id=result.local_case_id,
                    source_status=result.status,
                    duration_ms=result.duration_ms,
                    failure_summary=result.failure_summary,
                )
                for result in run.case_results
            ),
            attachments=tuple(
                AttachmentContract(
                    relative_path=artifact.relative_path,
                    checksum_sha256=artifact.checksum_sha256,
                    size_bytes=artifact.size_bytes,
                    media_type=artifact.media_type,
                )
                for artifact in run.artifacts
            ),
            confirmation_digest=confirmation_digest,
        )


class PublishResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    destination: str = "pingcode_testhub"
    state: PublishState
    duplicate: bool = False
    reasons: tuple[str, ...] = ()
    remote_plan_id: str | None = None
    remote_run_ids: tuple[str, ...] = ()
    remote_attachment_ids: tuple[str, ...] = ()


class TestRunPublishAdapter(ABC):
    @abstractmethod
    def publish(self, envelope: RunPublishEnvelope) -> PublishResult: ...


class DisabledPingCodeRunPublisher(TestRunPublishAdapter):
    def __init__(self, database: Database) -> None:
        self.database = database

    def publish(self, envelope: RunPublishEnvelope) -> PublishResult:
        reasons = [
            "live PingCode TestHub plan/run/result/attachment contracts are not verified",
            "live PingCode writes are disabled",
        ]
        if envelope.test_library_id is None:
            reasons.append("test_library_id is not configured")
        payload = envelope.model_dump(mode="json")
        created = self.database.record_run_publish(
            run_id=envelope.run_id,
            destination="pingcode_testhub",
            request_payload=payload,
            status="disabled",
            error_code="LIVE_CONTRACT_UNVERIFIED",
        )
        self.database.audit(
            trace_id=envelope.confirmation_digest,
            actor="local_tester",
            action="publish_test_run",
            resource=envelope.run_id,
            outcome="disabled" if created else "duplicate_disabled",
        )
        return PublishResult(
            run_id=envelope.run_id,
            state=PublishState.DISABLED,
            duplicate=not created,
            reasons=tuple(reasons),
        )


class MockPingCodeRunPublisher(TestRunPublishAdapter):
    """Contract-test adapter. It never performs network I/O."""

    def __init__(self) -> None:
        self.requests: list[RunPublishEnvelope] = []

    def publish(self, envelope: RunPublishEnvelope) -> PublishResult:
        duplicate = any(item.run_id == envelope.run_id for item in self.requests)
        if not duplicate:
            self.requests.append(envelope)
        return PublishResult(
            run_id=envelope.run_id,
            state=PublishState.MOCK,
            duplicate=duplicate,
            reasons=("mock contract only; no PingCode request was sent",),
            remote_plan_id=f"mock-plan-{envelope.run_id}",
        )
