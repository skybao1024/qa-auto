from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import respx
from pydantic import SecretStr

from qa_auto.config import (
    FrameworkConfig,
    PingCodeConfig,
    ProjectConfig,
    QaAutoConfig,
    write_config,
)
from qa_auto.defects.remote_service import PingCodeBugService
from qa_auto.domain.models import QaErrorCode
from qa_auto.domain.runs import CaseResult, CaseStatus, RunnerInfo, RunStatus
from qa_auto.domain.runs import TestRun as RunModel
from qa_auto.pingcode.errors import PingCodeError
from qa_auto.reporting import ReportWriter
from qa_auto.storage.database import Database

PROJECT_ID = "6a7f1ab8254386217e598393"
BUG_TYPE_ID = "b" * 24
STATE_ID = "c" * 24


async def access_token() -> SecretStr:
    return SecretStr("unit-test-token")


def failed_run(run_id: str) -> RunModel:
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
                local_case_id="case-pulsebox-http",
                name="PulseBox should require HTTPS",
                status=CaseStatus.FAILED,
                failure_summary="Expected HTTPS upgrade; received HTTP 200",
            ),
        ),
        at=datetime(2026, 8, 15, 0, 1, tzinfo=UTC),
    )


def service(tmp_path: Path, run_id: str = "run-bug-submit-0001") -> PingCodeBugService:
    config = QaAutoConfig(
        project=ProjectConfig(name="local-project"),
        frameworks=[FrameworkConfig(type="pytest", command="pytest --junitxml={junit_path}")],
        pingcode=PingCodeConfig(project_id=PROJECT_ID),
    )
    write_config(tmp_path / "qa-auto.yaml", config)
    database = Database(tmp_path / ".qa-auto" / "state.db")
    database.initialize()
    run = failed_run(run_id)
    database.record_test_run(run)
    report_path = ReportWriter(tmp_path).write(run, "safe local evidence")
    database.record_test_run(run, report_path=report_path.as_posix())
    return PingCodeBugService(database, tmp_path, access_token)


def page(values: list[dict[str, object]]) -> dict[str, object]:
    return {"page_size": 100, "page_index": 0, "total": len(values), "values": values}


def mock_schema(*, times: int = 1, states: list[dict[str, object]] | None = None) -> None:
    type_response = httpx.Response(
        200,
        json=page([{"id": BUG_TYPE_ID, "name": "缺陷", "group": "bug"}]),
    )
    state_response = httpx.Response(
        200,
        json=page(states or [{"id": STATE_ID, "name": "新建", "type": "pending"}]),
    )
    property_response = httpx.Response(
        200,
        json=page(
            [
                {
                    "id": "severity",
                    "name": "严重程度",
                    "type": "select",
                    "options": [{"_id": "normal", "text": "一般"}],
                }
            ]
        ),
    )
    for path, response in (
        ("types", type_response),
        ("states", state_response),
        ("properties", property_response),
    ):
        respx.get(f"https://open.pingcode.com/v1/project/work_item/{path}").mock(
            side_effect=[response for _ in range(times)]
        )


@respx.mock
def test_discovers_exact_bug_contract_and_previews_all_failures(tmp_path: Path) -> None:
    bug_service = service(tmp_path)
    mock_schema()

    preview = asyncio.run(bug_service.preview("run-bug-submit-0001"))

    assert preview.bug_schema.project_id == PROJECT_ID
    assert preview.bug_schema.bug_type.group == "bug"
    assert preview.bug_schema.default_state_id == STATE_ID
    assert preview.authorization_enforced_by == "pingcode_api_credential"
    assert len(preview.candidates) == 1
    assert preview.candidates[0].request.state_id == STATE_ID
    assert preview.candidates[0].request.project_id == PROJECT_ID


@respx.mock
def test_confirmed_preview_creates_once_and_deduplicates_locally(tmp_path: Path) -> None:
    bug_service = service(tmp_path)
    mock_schema(times=4)
    create_route = respx.post("https://open.pingcode.com/v1/project/work_items").mock(
        return_value=httpx.Response(
            201,
            json={
                "id": "d" * 24,
                "identifier": "PUL-1",
                "project": {"id": PROJECT_ID},
            },
        )
    )
    preview = asyncio.run(bug_service.preview("run-bug-submit-0001"))

    result = asyncio.run(
        bug_service.create(
            "run-bug-submit-0001",
            confirmed_preview_id=preview.preview_id,
            confirmed=True,
        )
    )
    duplicate_preview = asyncio.run(bug_service.preview("run-bug-submit-0001"))
    duplicate = asyncio.run(
        bug_service.create(
            "run-bug-submit-0001",
            confirmed_preview_id=duplicate_preview.preview_id,
            confirmed=True,
        )
    )

    assert result.pingcode_writes == 1
    assert result.results[0].state == "created"
    assert result.results[0].remote_identifier == "PUL-1"
    assert duplicate.pingcode_writes == 0
    assert duplicate.results[0].state == "duplicate"
    assert create_route.call_count == 1


@respx.mock
def test_pingcode_api_credential_enforces_permission(tmp_path: Path) -> None:
    bug_service = service(tmp_path)
    mock_schema(times=2)
    respx.post("https://open.pingcode.com/v1/project/work_items").mock(
        return_value=httpx.Response(403, json={"code": "100035"})
    )
    preview = asyncio.run(bug_service.preview("run-bug-submit-0001"))

    with pytest.raises(PingCodeError) as exc_info:
        asyncio.run(
            bug_service.create(
                "run-bug-submit-0001",
                confirmed_preview_id=preview.preview_id,
                confirmed=True,
            )
        )

    assert exc_info.value.code is QaErrorCode.PERMISSION_DENIED
    record = bug_service.database.get_idempotency(preview.candidates[0].draft.idempotency_key)
    assert record is not None
    assert record["status"] == "failed"


@respx.mock
def test_ambiguous_initial_state_requires_discovered_state_id(tmp_path: Path) -> None:
    bug_service = service(tmp_path)
    mock_schema(
        states=[
            {"id": "c" * 24, "name": "待处理 A", "type": "pending"},
            {"id": "e" * 24, "name": "待处理 B", "type": "pending"},
        ]
    )

    with pytest.raises(ValueError, match="select one discovered state_id"):
        asyncio.run(bug_service.preview("run-bug-submit-0001"))
