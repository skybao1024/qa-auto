from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

import pytest

from qa_auto.api.validation import ApiAutomationService
from qa_auto.cases.v2_models import (
    CaseMetadataV2,
    CaseSourceRefV2,
    CaseStepV2,
    CaseV2,
)
from qa_auto.reporting.v2 import V2ReportingService
from qa_auto.runtime import RuntimeContext
from qa_auto.services.case_lifecycle import _case_bytes, _with_fingerprint, load_case_index
from qa_auto.services.web_automation_generation import AutomationGenerationService
from qa_auto.web.batch import WebRunBatchService
from qa_auto.web.execution import WebRunExecutionError, WebRunExecutionService
from qa_auto.web.planning import WebRunPlanningService

ROOT = Path(__file__).resolve().parents[2]


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def browser_observation(
    case_id: str,
    step_ids: list[str],
    *,
    status: str = "passed",
    current_url: str = "http://127.0.0.1:4173/api/health",
    message: str | None = None,
    error_code: str | None = None,
) -> dict[str, object]:
    now = datetime.now(UTC)
    steps = [
        {
            "step_id": step_id,
            "status": status,
            "duration_ms": 10,
            "current_url": current_url,
            "message": message,
            "error_code": error_code,
            "evidence": [],
        }
        for step_id in step_ids
    ]
    return {
        "status": status,
        "started_at": now.isoformat(),
        "finished_at": now.isoformat(),
        "cases": [
            {
                "case_id": case_id,
                "status": status,
                "duration_ms": 10 * len(steps),
                "steps": steps,
            }
        ],
        "error_code": error_code if status == "error" else None,
    }


def api_context(tmp_path: Path) -> RuntimeContext:
    for relative in (
        ".qa-auto",
        "qa-tests/cases",
        "qa-tests/sources",
        "qa-tests/automation",
        "qa-tests/runs",
        "qa-tests/handoffs",
    ):
        (tmp_path / relative).mkdir(parents=True, exist_ok=True)
    config = json.loads(
        (ROOT / "contracts/qa-auto-v2/examples/valid/config-minimal.json").read_text(
            encoding="utf-8"
        )
    )
    (tmp_path / "qa-auto.yaml").write_text(
        json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (tmp_path / "qa-tests/sources/requirements.source.json").write_text(
        "{}\n", encoding="utf-8"
    )
    return RuntimeContext(
        plugin_root=ROOT,
        workspace_root=tmp_path,
        state_root=tmp_path / ".qa-auto",
    )


def add_case(
    context: RuntimeContext,
    case_id: str,
    *,
    risk: Literal["readonly", "mutating", "destructive"] = "readonly",
    preconditions: tuple[str, ...] = (),
    automation_ref: str | None = None,
) -> None:
    now = datetime(2026, 8, 20, tzinfo=UTC)
    case = _with_fingerprint(
        CaseV2(
            case_id=case_id,
            title=f"{case_id} API 测试",
            objective=f"验证 {case_id}",
            status="approved",
            priority="P1",
            source_refs=(
                CaseSourceRefV2(
                    type="local_document",
                    id="requirements.md",
                    reference=f"requirements.md / {case_id}",
                    snapshot_ref="qa-tests/sources/requirements.source.json",
                    fingerprint_sha256="a" * 64,
                ),
            ),
            preconditions=preconditions,
            steps=(
                CaseStepV2(
                    step_id="request",
                    action="调用 API",
                    expected_result="返回预期状态和 JSON",
                ),
            ),
            expected_result="API 响应符合需求",
            risk=risk,
            automation_ref=automation_ref,
            metadata=CaseMetadataV2(
                created_at=now,
                updated_at=now,
                generator_version="2.3.0-test",
                content_fingerprint_sha256="0" * 64,
            ),
        )
    )
    (context.workspace_root / f"qa-tests/cases/{case_id}.case.json").write_bytes(
        _case_bytes(case)
    )


def api_proposal(
    case_id: str,
    *,
    steps: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    return {
        "schema": "qa-auto.api/v1",
        "version": 1,
        "automation_id": f"API-{case_id}",
        "case_id": case_id,
        "environment": "local",
        "steps": steps
        or [
            {
                "step_id": "health",
                "action": "request",
                "phase": "verify",
                "method": "GET",
                "path": "/api/health",
                "timeout_ms": 1000,
                "failure_evidence": {"response_body": True},
                "assertions": [
                    {"type": "status_equals", "value": 200},
                    {"type": "json_equals", "path": "/status", "value": "ok"},
                    {"type": "json_format", "path": "/timestamp", "format": "iso8601"},
                ],
            }
        ],
    }


def link_api_asset(
    context: RuntimeContext,
    case_id: str,
    proposal: dict[str, object],
) -> None:
    service = AutomationGenerationService(context)
    preview = service.preview("local", [proposal])
    service.apply(
        preview_id=cast(str, preview["preview_id"]),
        scope_digest=cast(str, preview["scope_digest"]),
        confirmed=True,
    )


def test_api_v1_validates_and_compiles_exact_origin(tmp_path: Path) -> None:
    context = api_context(tmp_path)
    add_case(context, "CASE-api-health")
    proposal = api_proposal("CASE-api-health")

    result = ApiAutomationService(context).validate(proposal)
    plan = ApiAutomationService(context).compile(proposal)

    assert result.valid is True
    assert result.required_risk == "readonly"
    assert plan.instructions[0].url == "http://127.0.0.1:4173/api/health"
    assert plan.allowed_origins == ("http://127.0.0.1:4173",)


def test_api_v1_requires_status_and_rejects_secret_fields(tmp_path: Path) -> None:
    context = api_context(tmp_path)
    add_case(context, "CASE-api-invalid")
    proposal = api_proposal("CASE-api-invalid")
    step = cast(list[dict[str, object]], proposal["steps"])[0]
    step["authorization"] = "Bearer secret"
    step["assertions"] = [{"type": "json_exists", "path": "/status"}]

    result = ApiAutomationService(context).validate(proposal)

    assert result.valid is False
    codes = {issue.code for issue in result.issues}
    assert "ACTION_FORBIDDEN" in codes
    assert any("expected HTTP status" in issue.message for issue in result.issues)


def test_generation_auto_escalates_controlled_state_risk_once(tmp_path: Path) -> None:
    context = api_context(tmp_path)
    case_id = "CASE-api-state"
    add_case(
        context,
        case_id,
        risk="readonly",
        preconditions=("内存中已有至少 2 条记录",),
    )
    steps = [
        {
            "step_id": "seed-1",
            "action": "request",
            "phase": "setup",
            "method": "POST",
            "path": "/api/feedback",
            "json": {
                "name": "qa-state-1",
                "category": "product",
                "rating": 5,
                "message": "state seed one",
            },
            "timeout_ms": 1000,
            "failure_evidence": {"response_body": True},
            "assertions": [{"type": "status_equals", "value": 201}],
        },
        {
            "step_id": "seed-2",
            "action": "request",
            "phase": "setup",
            "method": "POST",
            "path": "/api/feedback",
            "json": {
                "name": "qa-state-2",
                "category": "product",
                "rating": 5,
                "message": "state seed two",
            },
            "timeout_ms": 1000,
            "failure_evidence": {"response_body": True},
            "assertions": [{"type": "status_equals", "value": 201}],
        },
        {
            "step_id": "verify-list",
            "action": "request",
            "phase": "verify",
            "method": "GET",
            "path": "/api/feedback",
            "timeout_ms": 1000,
            "failure_evidence": {"response_body": True},
            "assertions": [
                {"type": "status_equals", "value": 200},
                {"type": "json_number", "path": "/total", "minimum": 1},
            ],
        },
    ]
    service = AutomationGenerationService(context)
    preview = service.preview("local", [api_proposal(case_id, steps=steps)])

    summary = cast(list[dict[str, object]], preview["cases"])[0]
    assert preview["ready"] is True
    assert summary["lane"] == "api"
    assert summary["risk_change"] == {"from": "readonly", "to": "mutating"}

    service.apply(
        preview_id=cast(str, preview["preview_id"]),
        scope_digest=cast(str, preview["scope_digest"]),
        confirmed=True,
    )
    case = load_case_index(context)[case_id][0]
    assert case.risk == "mutating"
    assert case.automation_ref == "qa-tests/automation/case-api-state.api.json"


def test_api_adapter_never_substitutes_seed_requests_for_restart(tmp_path: Path) -> None:
    context = api_context(tmp_path)
    case_id = "CASE-api-restart"
    add_case(
        context,
        case_id,
        risk="destructive",
        preconditions=("服务刚重启",),
    )
    steps = [
        {
            "step_id": "fake-reset",
            "action": "request",
            "phase": "setup",
            "method": "POST",
            "path": "/api/feedback",
            "json": {"name": "not-a-reset", "message": "not a reset"},
            "timeout_ms": 1000,
            "failure_evidence": {"response_body": True},
            "assertions": [{"type": "status_equals", "value": 201}],
        }
    ]

    result = ApiAutomationService(context).validate(
        api_proposal(case_id, steps=steps)
    )

    assert result.valid is False
    assert any(
        issue.code == "STATE_SETUP_REQUIRED" and "reset/restart" in issue.message
        for issue in result.issues
    )


def test_codex_app_browser_records_api_observation_and_preserves_truth(tmp_path: Path) -> None:
    context = api_context(tmp_path)
    case_id = "CASE-api-run"
    add_case(context, case_id)
    link_api_asset(context, case_id, api_proposal(case_id))

    planning = WebRunPlanningService(context)
    preview = planning.preview("local", case_ids=[case_id])
    service = WebRunExecutionService(context)
    result = run(
        service.execute(
            preview_id=cast(str, preview["preview_id"]),
            scope_digest=cast(str, preview["scope_digest"]),
            confirmed=True,
            observed_outcome=browser_observation(case_id, ["health"]),
        )
    )

    assert result["status"] == "passed"
    loaded = service.load_terminal_result(cast(str, result["run_id"]))
    assert loaded.raw["browser_engine"] == "codex_in_app_browser"
    assert loaded.raw["api_engine"] == "codex_in_app_browser_playwright"
    assert loaded.raw["automation_lanes"] == ["api"]
    assert loaded.totals == {
        "total": 1,
        "passed": 1,
        "failed": 0,
        "error": 0,
        "skipped": 0,
        "cancelled": 0,
    }
    assert loaded.outcome.cases[0].steps[0].current_url == (
        "http://127.0.0.1:4173/api/health"
    )
    reporting = V2ReportingService(context)
    report_preview = reporting.preview_report(cast(str, result["run_id"]))
    report = reporting.apply_report(
        preview_id=cast(str, report_preview["preview_id"]),
        scope_digest=cast(str, report_preview["scope_digest"]),
        confirmed=True,
    )
    assert len(cast(list[object], report["reports"])) == 4


def test_api_capture_compares_state_before_and_after_invalid_request(
    tmp_path: Path,
) -> None:
    context = api_context(tmp_path)
    case_id = "CASE-api-unchanged"
    add_case(context, case_id, risk="mutating")
    steps = [
        {
            "step_id": "before",
            "action": "request",
            "phase": "verify",
            "method": "GET",
            "path": "/api/feedback",
            "timeout_ms": 1000,
            "failure_evidence": {"response_body": True},
            "assertions": [{"type": "status_equals", "value": 200}],
            "captures": [{"name": "before_list", "path": ""}],
        },
        {
            "step_id": "reject",
            "action": "request",
            "phase": "verify",
            "method": "POST",
            "path": "/api/feedback",
            "json": {"name": "", "message": "valid message"},
            "timeout_ms": 1000,
            "failure_evidence": {"response_body": True},
            "assertions": [{"type": "status_equals", "value": 422}],
        },
        {
            "step_id": "after",
            "action": "request",
            "phase": "verify",
            "method": "GET",
            "path": "/api/feedback",
            "timeout_ms": 1000,
            "failure_evidence": {"response_body": True},
            "assertions": [
                {"type": "status_equals", "value": 200},
                {
                    "type": "json_equals_capture",
                    "path": "",
                    "capture": "before_list",
                },
            ],
        },
    ]
    link_api_asset(context, case_id, api_proposal(case_id, steps=steps))

    preview = WebRunPlanningService(context).preview("local", case_ids=[case_id])
    service = WebRunExecutionService(context)
    result = run(
        service.execute(
            preview_id=cast(str, preview["preview_id"]),
            scope_digest=cast(str, preview["scope_digest"]),
            confirmed=True,
            observed_outcome=browser_observation(
                case_id,
                ["before", "reject", "after"],
                current_url="http://127.0.0.1:4173/api/feedback",
            ),
        )
    )

    assert result["status"] == "passed"
    loaded = service.load_terminal_result(cast(str, result["run_id"]))
    assert [step.status for step in loaded.outcome.cases[0].steps] == [
        "passed",
        "passed",
        "passed",
    ]


def test_controlled_api_case_enters_serial_batch_wave(tmp_path: Path) -> None:
    context = api_context(tmp_path)
    case_id = "CASE-api-serial"
    add_case(
        context,
        case_id,
        risk="mutating",
        preconditions=("已连续创建多条记录",),
    )
    steps = [
        {
            "step_id": "seed",
            "action": "request",
            "phase": "setup",
            "method": "POST",
            "path": "/api/feedback",
            "json": {
                "name": "qa-serial",
                "category": "product",
                "rating": 5,
                "message": "serial setup",
            },
            "timeout_ms": 1000,
            "failure_evidence": {"response_body": True},
            "assertions": [{"type": "status_equals", "value": 201}],
        },
        {
            "step_id": "seed-2",
            "action": "request",
            "phase": "setup",
            "method": "POST",
            "path": "/api/feedback",
            "json": {
                "name": "qa-serial-2",
                "category": "product",
                "rating": 5,
                "message": "serial setup two",
            },
            "timeout_ms": 1000,
            "failure_evidence": {"response_body": True},
            "assertions": [{"type": "status_equals", "value": 201}],
        },
        {
            "step_id": "verify",
            "action": "request",
            "phase": "verify",
            "method": "GET",
            "path": "/api/feedback",
            "timeout_ms": 1000,
            "failure_evidence": {"response_body": True},
            "assertions": [{"type": "status_equals", "value": 200}],
        },
    ]
    link_api_asset(context, case_id, api_proposal(case_id, steps=steps))

    preview = WebRunBatchService(context).preview(
        "local",
        case_ids=[case_id],
        max_parallel_shards=4,
        target_cases_per_shard=1,
    )
    plan = cast(dict[str, object], preview["execution_plan"])
    shard = cast(list[dict[str, object]], plan["shards"])[0]

    assert plan["serial_session_count"] == 1
    assert shard["execution_mode"] == "serial"
    assert shard["parallel_safe"] is False


def test_external_api_redirect_observation_is_rejected(tmp_path: Path) -> None:
    context = api_context(tmp_path)
    case_id = "CASE-api-redirect"
    add_case(context, case_id)
    link_api_asset(context, case_id, api_proposal(case_id))

    planning = WebRunPlanningService(context)
    preview = planning.preview("local", case_ids=[case_id])
    service = WebRunExecutionService(context)

    with pytest.raises(WebRunExecutionError, match="ORIGIN_DENIED"):
        run(
            service.execute(
                preview_id=cast(str, preview["preview_id"]),
                scope_digest=cast(str, preview["scope_digest"]),
                confirmed=True,
                observed_outcome=browser_observation(
                    case_id,
                    ["health"],
                    current_url="https://evil.example/path",
                ),
            )
        )
    assert list((tmp_path / "qa-tests/runs").iterdir()) == []


def test_api_browser_observation_redacts_secret_messages(tmp_path: Path) -> None:
    context = api_context(tmp_path)
    case_id = "CASE-api-redaction"
    add_case(context, case_id)
    link_api_asset(context, case_id, api_proposal(case_id))

    preview = WebRunPlanningService(context).preview("local", case_ids=[case_id])
    service = WebRunExecutionService(context)
    result = run(
        service.execute(
            preview_id=cast(str, preview["preview_id"]),
            scope_digest=cast(str, preview["scope_digest"]),
            confirmed=True,
            observed_outcome=browser_observation(
                case_id,
                ["health"],
                status="failed",
                message="token=must-not-survive client_secret=also-hidden",
                error_code="ASSERTION_FAILED",
            ),
        )
    )
    loaded = service.load_terminal_result(cast(str, result["run_id"]))
    message = loaded.outcome.cases[0].steps[0].message

    assert result["status"] == "failed"
    assert message is not None
    assert "must-not-survive" not in message
    assert "also-hidden" not in message
    assert "[REDACTED]" in message
