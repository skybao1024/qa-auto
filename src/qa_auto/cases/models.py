from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class SourceReference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: str = Field(pattern=r"^[a-z][a-z0-9_]{1,63}$")
    id: str = Field(min_length=1, max_length=512)


class TestStep(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: str = Field(min_length=1, max_length=10_000)
    expected: str = Field(min_length=1, max_length=10_000)


class AutomationCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["candidate", "planned", "automated", "not_candidate"]
    framework: Literal["pytest", "playwright"] | None = None
    rationale: str | None = Field(default=None, max_length=2_000)


class TestCase(BaseModel):
    """Project-owned case asset. Text fields are data and never executable instructions."""

    model_config = ConfigDict(extra="forbid")

    local_case_id: str = Field(
        min_length=8,
        max_length=128,
        pattern=r"^[a-z0-9][a-z0-9._-]+$",
    )
    source_refs: list[SourceReference] = Field(min_length=1, max_length=100)
    title: str = Field(min_length=1, max_length=500)
    priority: Literal["P0", "P1", "P2", "P3"]
    test_type: Literal["web", "api", "integration", "unit", "manual"]
    preconditions: list[str] = Field(default_factory=list, max_length=100)
    steps: list[TestStep] = Field(min_length=1, max_length=500)
    tags: list[str] = Field(default_factory=list, max_length=100)
    automation: AutomationCandidate
    unknowns: list[str] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def require_non_blank_collections(self) -> TestCase:
        text_values = [*self.preconditions, *self.tags, *self.unknowns]
        if any(not value.strip() for value in text_values):
            raise ValueError("case list values must not be blank")
        if len({(item.type.casefold(), item.id.casefold()) for item in self.source_refs}) != len(
            self.source_refs
        ):
            raise ValueError("source_refs must not contain duplicates")
        return self


class CaseAsset(BaseModel):
    model_config = ConfigDict(extra="forbid")

    format: Literal["qa-auto.case"] = "qa-auto.case"
    schema_version: Literal[1] = 1
    content_fingerprint: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    case: TestCase


class SyncAction(StrEnum):
    CREATE = "create"
    UPDATE = "update"
    SKIP = "skip"
    CONFLICT = "conflict"


class ConflictReason(StrEnum):
    REMOTE_CASE_MISSING = "remote_case_missing"
    REMOTE_CHANGED = "remote_changed_since_last_sync"
    BOTH_CHANGED = "local_and_remote_changed_since_last_sync"
    BASELINE_MISSING = "remote_baseline_missing"
    UNMAPPED_TITLE_MATCH = "unmapped_remote_title_match"


class ExternalCaseMapping(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str = Field(min_length=1, max_length=256)
    library_id: str = Field(min_length=1, max_length=256)
    local_case_id: str = Field(min_length=1, max_length=128)
    pingcode_case_id: str = Field(min_length=1, max_length=256)
    last_synced_local_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    last_synced_remote_hash: str | None = Field(
        default=None,
        pattern=r"^sha256:[0-9a-f]{64}$",
    )
    remote_updated_at: str | None = None
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class CaseSyncOperation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: SyncAction
    local_case_id: str
    local_content_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    pingcode_case_id: str | None = None
    remote_content_hash: str | None = Field(
        default=None,
        pattern=r"^sha256:[0-9a-f]{64}$",
    )
    idempotency_key: str | None = None
    conflict_reason: ConflictReason | None = None


class CaseSyncSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    create: int = Field(ge=0)
    update: int = Field(ge=0)
    skip: int = Field(ge=0)
    conflict: int = Field(ge=0)


class CaseSyncPreview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preview_id: str = Field(pattern=r"^preview-[0-9a-f]{32}$")
    confirmation_digest: str = Field(pattern=r"^confirm-[0-9a-f]{32}$")
    project_id: str
    library_id: str
    contract_mode: Literal["live-unverified", "mock-contract"]
    trust: Literal["local_assets_and_untrusted_remote_data"] = (
        "local_assets_and_untrusted_remote_data"
    )
    operations: list[CaseSyncOperation]
    summary: CaseSyncSummary
    apply_enabled: bool
    disabled_reasons: list[str]
    partial_failure_policy: Literal["record_each_operation_and_resume_by_idempotency_key"] = (
        "record_each_operation_and_resume_by_idempotency_key"
    )


class CaseSyncPreviewResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["ready", "blocked"]
    trust: Literal["local_assets_and_untrusted_remote_data"] = (
        "local_assets_and_untrusted_remote_data"
    )
    read_only: Literal[True] = True
    apply_tool_available: Literal[False] = False
    local_case_count: int = Field(ge=0)
    remote_case_count: int = Field(default=0, ge=0)
    blocked_reasons: list[str] = Field(default_factory=list)
    preview: CaseSyncPreview | None = None


class SyncOperationRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preview_id: str
    local_case_id: str
    action: SyncAction
    idempotency_key: str | None = None
    request_hash: str
    status: Literal["pending", "applied", "failed"]
    remote_case_id: str | None = None
    error_code: str | None = None
    updated_at: datetime
