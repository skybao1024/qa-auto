from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from qa_auto.domain.runs import CaseStatus


class DefectPublishState(StrEnum):
    LOCAL_DRAFT = "local_draft"
    DISABLED = "disabled"
    MOCK = "mock"


class FailureFact(BaseModel):
    """A redacted, runner-owned failure fact used to create a draft."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    fingerprint: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    local_case_id: str = Field(min_length=1, max_length=255)
    case_name: str = Field(min_length=1, max_length=500)
    status: CaseStatus
    normalized_failure_summary: str = Field(min_length=1, max_length=4000)


class DefectEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str = Field(min_length=8, max_length=128)
    report_relative_path: str = Field(
        pattern=r"^\.qa-auto/runs/[a-zA-Z0-9][a-zA-Z0-9_.-]+/$"
    )
    files: tuple[Literal["report.html", "summary.json", "junit.xml", "run.log"], ...]


class DefectDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    draft_id: str = Field(pattern=r"^defect-draft-[0-9a-f]{32}$")
    idempotency_key: str = Field(pattern=r"^defect:[0-9a-f]{64}$")
    local_project_id: str = Field(min_length=1, max_length=255)
    pingcode_project_id: str | None = Field(default=None, max_length=255)
    dedup_window: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")
    source_run_id: str = Field(min_length=8, max_length=128)
    revision: str = Field(min_length=1, max_length=255)
    environment: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=255)
    failure: FailureFact
    evidence: DefectEvidence
    remote_actor: Literal["enterprise_application"] = "enterprise_application"
    remote_create_enabled: bool = True
    status_transition_requested: Literal[False] = False
    disabled_reasons: tuple[str, ...] = ()


class DefectDuplicateMatch(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    draft_id: str
    source_run_id: str
    status: str


class DefectDraftCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    draft: DefectDraft
    duplicate: DefectDuplicateMatch | None = None


class DefectDraftPreview(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    preview_id: str = Field(pattern=r"^defect-preview-[0-9a-f]{32}$")
    run_id: str
    candidates: tuple[DefectDraftCandidate, ...]
    read_only: Literal[True] = True
    requires_confirmation: Literal[True] = True
    remote_create_tool_available: Literal[True] = True
    side_effects_if_recorded: tuple[str, ...] = (
        "records local defect drafts and deduplication state in SQLite",
        "records a local audit event",
        "does not send any PingCode request; use the separate confirmed Bug submission tool",
    )


class DefectPublishResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    draft_id: str
    state: DefectPublishState
    duplicate: bool = False
    matched_source_run_id: str | None = None
    reasons: tuple[str, ...]
    remote_work_item_id: str | None = None


class DefectDraftRecordResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    preview_id: str
    run_id: str
    results: tuple[DefectPublishResult, ...]
    pingcode_write: Literal["not_requested"] = "not_requested"
