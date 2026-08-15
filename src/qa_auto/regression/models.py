from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from qa_auto.config import FrameworkKind
from qa_auto.domain.runs import RunStatus, TestRun

STABLE_REMOTE_ID = r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,255}$"
STABLE_LOCAL_CASE_ID = r"^[a-z0-9][a-z0-9._-]{7,127}$"


class BugQueryState(StrEnum):
    DISABLED = "disabled"
    MOCK = "mock"


class BugQueryContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    project_id: str = Field(pattern=STABLE_REMOTE_ID)
    bug_type_ids: tuple[str, ...]
    fixed_state_ids: tuple[str, ...]


class BugCandidateContract(BaseModel):
    """Exact remote IDs plus untrusted display data from a read-only adapter."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=STABLE_REMOTE_ID)
    identifier: str | None = Field(default=None, pattern=STABLE_REMOTE_ID)
    project_id: str = Field(pattern=STABLE_REMOTE_ID)
    type_id: str = Field(pattern=STABLE_REMOTE_ID)
    state_id: str = Field(pattern=STABLE_REMOTE_ID)
    title: str | None = Field(default=None, max_length=500)
    trust: Literal["untrusted_external_data"] = "untrusted_external_data"


class BugQueryResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    state: BugQueryState
    query: BugQueryContract | None = None
    candidates: tuple[BugCandidateContract, ...] = ()
    reasons: tuple[str, ...] = ()
    read_only: Literal[True] = True
    network_request_sent: Literal[False] = False


class RegressionSuggestion(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    local_case_id: str = Field(pattern=STABLE_LOCAL_CASE_ID)
    reason: str = Field(min_length=1, max_length=1000)


class RegressionSelectionReason(StrEnum):
    DIRECT_LINK = "direct_bug_link"
    SAME_MODULE = "same_module"
    SMOKE = "configured_smoke"
    AI_SUGGESTED = "ai_suggested"


class RegressionCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    local_case_id: str = Field(pattern=STABLE_LOCAL_CASE_ID)
    title: str = Field(min_length=1, max_length=500)
    mandatory: bool
    reasons: tuple[RegressionSelectionReason, ...]
    suggestion_reasons: tuple[str, ...] = ()


class RegressionExclusion(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    local_case_id: str = Field(pattern=STABLE_LOCAL_CASE_ID)
    title: str = Field(min_length=1, max_length=500)
    reason: str = Field(min_length=1, max_length=500)


class RegressionScopePreview(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    scope_id: str = Field(pattern=r"^regression-[0-9a-f]{64}$")
    runner_scope_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    work_item_id: str = Field(pattern=STABLE_REMOTE_ID)
    work_item_identifier: str | None = Field(default=None, pattern=STABLE_REMOTE_ID)
    project_id: str = Field(pattern=STABLE_REMOTE_ID)
    profile: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")
    framework: FrameworkKind
    runner_selection: str
    command_argv: tuple[str, ...]
    working_directory: str
    timeout_seconds: int = Field(ge=1)
    environment: str
    revision: str
    runner_available: bool
    candidates: tuple[RegressionCandidate, ...]
    exclusions: tuple[RegressionExclusion, ...]
    ready: bool
    blocked_reasons: tuple[str, ...]
    remote_bug_type_and_state_verified: Literal[False] = False
    requires_confirmation: Literal[True] = True
    side_effects_if_executed: tuple[str, ...] = (
        "executes only the qa-auto.yaml runner selection bound to this regression profile",
        "creates a new immutable local regression report and SQLite audit records",
        "records PingCode outcome publication as disabled without sending a network request",
        "does not close or change the selected Bug",
    )


class RegressionEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    relative_path: str = Field(pattern=r"^[a-zA-Z0-9.][a-zA-Z0-9_./-]{0,1023}$")
    checksum_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(ge=0)

    @field_validator("relative_path")
    @classmethod
    def safe_relative_path(cls, value: str) -> str:
        if value.startswith("/") or any(part in {"", ".", ".."} for part in value.split("/")):
            raise ValueError("regression evidence path must be safe and relative")
        return value


class RegressionOutcomeEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    confirmed_scope_id: str = Field(pattern=r"^regression-[0-9a-f]{64}$")
    project_id: str = Field(pattern=STABLE_REMOTE_ID)
    work_item_id: str = Field(pattern=STABLE_REMOTE_ID)
    revision: str
    environment: str
    source_status: RunStatus
    local_case_ids: tuple[str, ...]
    evidence: tuple[RegressionEvidence, ...]
    remote_actor: Literal["enterprise_application"] = "enterprise_application"
    close_bug: Literal[False] = False
    status_transition: None = None


class RegressionPublishState(StrEnum):
    DISABLED = "disabled"
    MOCK = "mock"


class RegressionPublishResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    work_item_id: str
    state: RegressionPublishState
    duplicate: bool = False
    reasons: tuple[str, ...]
    remote_evidence_ids: tuple[str, ...] = ()
    bug_closed: Literal[False] = False


class RegressionExecutionResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run: TestRun
    report_path: str
    publish: RegressionPublishResult
