from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from qa_auto.config import (
    FrameworkConfig,
    PingCodeConfig,
    ProjectConfig,
    QaAutoConfig,
    write_config,
)
from qa_auto.defects.fingerprint import failure_fingerprint
from qa_auto.defects.models import DefectPublishState
from qa_auto.defects.publish import MockPingCodeDefectPublisher
from qa_auto.defects.service import DefectDraftService
from qa_auto.domain.runs import CaseResult, CaseStatus, RunnerInfo, RunStatus
from qa_auto.domain.runs import TestRun as RunModel
from qa_auto.reporting import ReportWriter
from qa_auto.storage.database import Database


def failed_run(
    run_id: str,
    *,
    summary: str = "AssertionError at line 42; address 0xabc",
) -> RunModel:
    queued = RunModel(
        run_id=run_id,
        project_id="local-project",
        revision="rev-1",
        runner=RunnerInfo(framework="pytest"),
    )
    running = queued.transition(RunStatus.RUNNING, at=datetime(2026, 8, 15, tzinfo=UTC))
    return running.with_results(
        status=RunStatus.FAILED,
        case_results=(
            CaseResult(
                local_case_id="case-login-failure",
                name="Login Authorization: Bearer should-not-leak",
                status=CaseStatus.FAILED,
                failure_summary=summary,
            ),
        ),
        at=datetime(2026, 8, 15, 0, 1, tzinfo=UTC),
    )


def defect_service(tmp_path: Path, run: RunModel) -> DefectDraftService:
    config = QaAutoConfig(
        project=ProjectConfig(name="local-project"),
        frameworks=[FrameworkConfig(type="pytest", command="pytest --junitxml={junit_path}")],
        pingcode=PingCodeConfig(project_id="allowlisted-project"),
    )
    write_config(tmp_path / "qa-auto.yaml", config)
    database = Database(tmp_path / ".qa-auto" / "state.db")
    database.initialize()
    database.record_test_run(run)
    report_path = ReportWriter(tmp_path).write(run, "client_secret=should-not-leak")
    database.record_test_run(run, report_path=report_path.as_posix())
    return DefectDraftService(database, tmp_path)


def test_failure_fingerprint_normalizes_volatile_values_and_redacts_secrets() -> None:
    first = failed_run(
        "run-fingerprint-0001",
        summary=(
            "failed at line 20 0xabcdef 2026-08-15T10:00:00Z "
            "550e8400-e29b-41d4-a716-446655440000 password=hunter2"
        ),
    )
    second = failed_run(
        "run-fingerprint-0002",
        summary=(
            "failed at line 99 0x123456 2026-08-16T11:12:13Z "
            "123e4567-e89b-42d3-a456-426614174000 password=different"
        ),
    )

    first_fingerprint = failure_fingerprint(first, first.case_results[0])
    second_fingerprint = failure_fingerprint(second, second.case_results[0])

    assert first_fingerprint == second_fingerprint
    with pytest.raises(ValueError, match="failed or error"):
        failure_fingerprint(
            first,
            CaseResult(
                local_case_id="case-passed-0001",
                name="passed",
                status=CaseStatus.PASSED,
            ),
        )


def test_defect_draft_preview_and_confirmed_record_are_locally_idempotent(
    tmp_path: Path,
) -> None:
    service = defect_service(tmp_path, failed_run("run-defect-0001"))

    preview = service.preview("run-defect-0001")
    draft = preview.candidates[0].draft

    assert preview.read_only is True
    assert draft.remote_create_enabled is True
    assert draft.status_transition_requested is False
    assert "should-not-leak" not in draft.model_dump_json()
    assert preview.candidates[0].duplicate is None
    with pytest.raises(ValueError, match="exact defect draft preview"):
        service.record(
            "run-defect-0001",
            confirmed_preview_id="defect-preview-" + "0" * 32,
            confirmed=True,
        )

    first = service.record(
        "run-defect-0001",
        confirmed_preview_id=preview.preview_id,
        confirmed=True,
    )
    second_preview = service.preview("run-defect-0001")
    second = service.record(
        "run-defect-0001",
        confirmed_preview_id=second_preview.preview_id,
        confirmed=True,
    )

    assert first.results[0].state is DefectPublishState.LOCAL_DRAFT
    assert first.results[0].duplicate is False
    assert second.results[0].duplicate is True
    assert second_preview.candidates[0].duplicate is not None
    assert second_preview.candidates[0].duplicate.source_run_id == "run-defect-0001"


def test_mock_defect_publisher_is_memory_only_and_deduplicates(tmp_path: Path) -> None:
    preview = defect_service(tmp_path, failed_run("run-defect-mock-0001")).preview(
        "run-defect-mock-0001"
    )
    draft = preview.candidates[0].draft
    publisher = MockPingCodeDefectPublisher()

    first = publisher.publish(draft, trace_id=preview.preview_id)
    second = publisher.publish(draft, trace_id=preview.preview_id)

    assert first.state is DefectPublishState.MOCK
    assert first.duplicate is False
    assert second.duplicate is True
    assert len(publisher.requests) == 1


def test_same_failure_in_a_later_run_matches_the_first_dedup_record(tmp_path: Path) -> None:
    first_run = failed_run("run-defect-window-0001")
    service = defect_service(tmp_path, first_run)
    first_preview = service.preview(first_run.run_id)
    service.record(
        first_run.run_id,
        confirmed_preview_id=first_preview.preview_id,
        confirmed=True,
    )
    second_run = failed_run("run-defect-window-0002")
    service.database.record_test_run(second_run)
    report_path = ReportWriter(tmp_path).write(second_run, "safe")
    service.database.record_test_run(second_run, report_path=report_path.as_posix())

    second_preview = service.preview(second_run.run_id)
    duplicate = second_preview.candidates[0].duplicate

    assert duplicate is not None
    assert duplicate.draft_id == first_preview.candidates[0].draft.draft_id
    assert duplicate.source_run_id == first_run.run_id
