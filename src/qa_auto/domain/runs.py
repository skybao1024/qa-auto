from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from pathlib import PurePosixPath
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    PASSED = "passed"
    FAILED = "failed"
    SKIPPED = "skipped"
    ERROR = "error"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


class CaseStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    SKIPPED = "skipped"
    ERROR = "error"


class TriggerKind(StrEnum):
    MANUAL = "manual"
    PINGCODE_BUG_REGRESSION = "pingcode_bug_regression"


class ArtifactType(StrEnum):
    REPORT = "report"
    SUMMARY = "summary"
    JUNIT = "junit"
    LOG = "log"
    SCREENSHOT = "screenshot"
    VIDEO = "video"
    TRACE = "trace"
    OTHER = "other"


TERMINAL_STATUSES = {
    RunStatus.PASSED,
    RunStatus.FAILED,
    RunStatus.SKIPPED,
    RunStatus.ERROR,
    RunStatus.CANCELLED,
    RunStatus.TIMED_OUT,
}
ALLOWED_TRANSITIONS = {
    RunStatus.QUEUED: {RunStatus.RUNNING, RunStatus.CANCELLED, RunStatus.ERROR},
    RunStatus.RUNNING: TERMINAL_STATUSES,
}


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("run timestamps must be timezone-aware UTC values")
    return value.astimezone(UTC)


class RunTotals(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    passed: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    skipped: int = Field(default=0, ge=0)
    error: int = Field(default=0, ge=0)

    @property
    def total(self) -> int:
        return self.passed + self.failed + self.skipped + self.error


class EvidenceReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    artifact_name: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=500)


class CaseResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    local_case_id: str = Field(min_length=1, max_length=255)
    name: str = Field(min_length=1, max_length=500)
    classname: str | None = Field(default=None, max_length=500)
    status: CaseStatus
    duration_ms: int = Field(default=0, ge=0)
    failure_summary: str | None = Field(default=None, max_length=4000)
    evidence: tuple[EvidenceReference, ...] = ()


class Artifact(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    type: ArtifactType
    relative_path: str = Field(min_length=1, max_length=1024)
    checksum_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(ge=0)
    media_type: str | None = Field(default=None, max_length=255)

    @field_validator("relative_path")
    @classmethod
    def safe_relative_path(cls, value: str) -> str:
        path = PurePosixPath(value)
        if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
            raise ValueError("artifact path must be a safe relative path")
        return path.as_posix()


class RunnerInfo(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    framework: str = Field(min_length=1, max_length=64)
    version: str | None = Field(default=None, max_length=128)
    node: str = Field(default="local", min_length=1, max_length=128)
    command_summary: tuple[str, ...] = ()


class RunTrigger(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: TriggerKind = TriggerKind.MANUAL
    requested_by: str = Field(default="local_tester", min_length=1, max_length=255)


class RunCorrelation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    pingcode_project_id: str | None = Field(default=None, max_length=255)
    pingcode_library_id: str | None = Field(default=None, max_length=255)
    pingcode_plan_id: str | None = Field(default=None, max_length=255)
    pingcode_work_item_id: str | None = Field(default=None, max_length=255)
    pingcode_case_ids: tuple[str, ...] = ()


class TestRun(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str = Field(min_length=8, max_length=128, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]+$")
    project_id: str = Field(min_length=1, max_length=255)
    revision: str = Field(default="unversioned", min_length=1, max_length=255)
    environment: str = Field(default="local", pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")
    status: RunStatus = RunStatus.QUEUED
    started_at: datetime | None = None
    finished_at: datetime | None = None
    totals: RunTotals = Field(default_factory=RunTotals)
    case_results: tuple[CaseResult, ...] = ()
    artifacts: tuple[Artifact, ...] = ()
    runner: RunnerInfo
    trigger: RunTrigger = Field(default_factory=RunTrigger)
    correlation: RunCorrelation = Field(default_factory=RunCorrelation)
    failure_summary: str | None = Field(default=None, max_length=4000)

    @field_validator("started_at", "finished_at")
    @classmethod
    def utc_timestamps(cls, value: datetime | None) -> datetime | None:
        return _utc(value) if value is not None else None

    @model_validator(mode="after")
    def consistent_run(self) -> Self:
        calculated = RunTotals(
            passed=sum(result.status is CaseStatus.PASSED for result in self.case_results),
            failed=sum(result.status is CaseStatus.FAILED for result in self.case_results),
            skipped=sum(result.status is CaseStatus.SKIPPED for result in self.case_results),
            error=sum(result.status is CaseStatus.ERROR for result in self.case_results),
        )
        if self.case_results and calculated != self.totals:
            raise ValueError("run totals must exactly match raw case results")
        if self.status is RunStatus.PASSED and (
            self.totals.total == 0
            or self.totals.passed == 0
            or self.totals.failed > 0
            or self.totals.error > 0
        ):
            raise ValueError("passed run status cannot override raw failed/error/empty results")
        if self.status is RunStatus.FAILED and self.totals.failed == 0:
            raise ValueError("failed run status requires at least one raw failed result")
        if self.status is RunStatus.SKIPPED and (
            self.totals.total == 0 or self.totals.skipped != self.totals.total
        ):
            raise ValueError("skipped run status requires all raw results to be skipped")
        if self.status is RunStatus.QUEUED and self.started_at is not None:
            raise ValueError("queued runs cannot have a start time")
        if self.status is RunStatus.RUNNING and self.started_at is None:
            raise ValueError("running runs require a start time")
        if self.status in TERMINAL_STATUSES:
            if self.started_at is None or self.finished_at is None:
                raise ValueError("terminal runs require start and finish times")
            if self.finished_at < self.started_at:
                raise ValueError("run finish time cannot precede start time")
        elif self.finished_at is not None:
            raise ValueError("non-terminal runs cannot have a finish time")
        return self

    def transition(self, status: RunStatus, *, at: datetime | None = None) -> TestRun:
        allowed = ALLOWED_TRANSITIONS.get(self.status, set())
        if status not in allowed:
            raise ValueError(
                f"invalid run status transition: {self.status.value} -> {status.value}"
            )
        timestamp = _utc(at or datetime.now(UTC))
        values = self.model_dump()
        values["status"] = status
        if status is RunStatus.RUNNING:
            values["started_at"] = timestamp
        elif status in TERMINAL_STATUSES:
            values["started_at"] = self.started_at or timestamp
            values["finished_at"] = timestamp
        return TestRun.model_validate(values)

    def with_results(
        self,
        *,
        status: RunStatus,
        case_results: tuple[CaseResult, ...],
        artifacts: tuple[Artifact, ...] = (),
        failure_summary: str | None = None,
        at: datetime | None = None,
    ) -> TestRun:
        if self.status is not RunStatus.RUNNING or status not in TERMINAL_STATUSES:
            raise ValueError("results can only finalize a running run")
        timestamp = _utc(at or datetime.now(UTC))
        totals = RunTotals(
            passed=sum(result.status is CaseStatus.PASSED for result in case_results),
            failed=sum(result.status is CaseStatus.FAILED for result in case_results),
            skipped=sum(result.status is CaseStatus.SKIPPED for result in case_results),
            error=sum(result.status is CaseStatus.ERROR for result in case_results),
        )
        return TestRun.model_validate(
            {
                **self.model_dump(),
                "status": status,
                "finished_at": timestamp,
                "totals": totals,
                "case_results": case_results,
                "artifacts": artifacts,
                "failure_summary": failure_summary,
            }
        )
