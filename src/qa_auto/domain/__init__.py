"""Domain models independent of test frameworks and PingCode wire details."""

from qa_auto.domain.runs import (
    Artifact,
    ArtifactType,
    CaseResult,
    CaseStatus,
    RunCorrelation,
    RunnerInfo,
    RunStatus,
    RunTotals,
    RunTrigger,
    TestRun,
    TriggerKind,
)

__all__ = [
    "Artifact",
    "ArtifactType",
    "CaseResult",
    "CaseStatus",
    "RunCorrelation",
    "RunStatus",
    "RunTotals",
    "RunTrigger",
    "RunnerInfo",
    "TestRun",
    "TriggerKind",
]
