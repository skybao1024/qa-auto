from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from qa_auto.domain.runs import (
    Artifact,
    ArtifactType,
    CaseResult,
    CaseStatus,
    RunnerInfo,
    RunStatus,
    RunTotals,
)
from qa_auto.domain.runs import (
    TestRun as RunModel,
)


def queued_run() -> RunModel:
    return RunModel(
        run_id="run-model-0001",
        project_id="sample",
        runner=RunnerInfo(framework="pytest", command_summary=("pytest", "-q")),
    )


def test_run_id_and_models_are_immutable_and_transitions_are_strict() -> None:
    queued = queued_run()
    with pytest.raises(ValidationError):
        queued.run_id = "changed"  # type: ignore[misc]

    started = queued.transition(
        RunStatus.RUNNING,
        at=datetime(2026, 8, 15, 8, tzinfo=timezone(timedelta(hours=8))),
    )
    assert started.started_at == datetime(2026, 8, 15, 0, tzinfo=UTC)
    finished = started.with_results(
        status=RunStatus.PASSED,
        case_results=(CaseResult(local_case_id="case-1", name="works", status=CaseStatus.PASSED),),
        at=datetime(2026, 8, 15, 0, 1, tzinfo=UTC),
    )
    assert finished.run_id == queued.run_id
    assert finished.totals == RunTotals(passed=1)
    with pytest.raises(ValueError, match="invalid run status transition"):
        finished.transition(RunStatus.RUNNING)


def test_run_rejects_naive_time_and_inaccurate_totals() -> None:
    with pytest.raises(ValidationError, match="timezone-aware"):
        RunModel(
            run_id="run-naive-0001",
            project_id="sample",
            status=RunStatus.RUNNING,
            started_at=datetime(2026, 8, 15),
            runner=RunnerInfo(framework="junit"),
        )
    with pytest.raises(ValidationError, match="cannot override"):
        RunModel(
            run_id="run-lie-0001",
            project_id="sample",
            status=RunStatus.PASSED,
            started_at=datetime(2026, 8, 15, tzinfo=UTC),
            finished_at=datetime(2026, 8, 15, 0, 1, tzinfo=UTC),
            totals=RunTotals(failed=1),
            case_results=(
                CaseResult(local_case_id="case-1", name="failed", status=CaseStatus.FAILED),
            ),
            runner=RunnerInfo(framework="junit"),
        )
    with pytest.raises(ValidationError, match="totals must exactly match"):
        RunModel(
            run_id="run-total-0001",
            project_id="sample",
            status=RunStatus.ERROR,
            started_at=datetime(2026, 8, 15, tzinfo=UTC),
            finished_at=datetime(2026, 8, 15, 0, 1, tzinfo=UTC),
            totals=RunTotals(passed=1),
            case_results=(CaseResult(local_case_id="case-1", name="bad", status=CaseStatus.ERROR),),
            runner=RunnerInfo(framework="junit"),
        )


def test_artifact_paths_cannot_escape_report() -> None:
    with pytest.raises(ValidationError, match="safe relative"):
        Artifact(
            type=ArtifactType.TRACE,
            relative_path="../secret.zip",
            checksum_sha256="a" * 64,
            size_bytes=1,
        )
