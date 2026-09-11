from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

import pytest

from qa_auto.cases.v2_models import (
    CaseMetadataV2,
    CaseSourceRefV2,
    CaseStepV2,
    CaseV2,
)
from qa_auto.reporting.v2 import V2ReportingService
from qa_auto.runtime import RuntimeContext
from qa_auto.services.case_lifecycle import _case_bytes, _with_fingerprint
from qa_auto.web.batch import WebRunBatchError, WebRunBatchService
from qa_auto.web.execution import WebRunExecutionService
from qa_auto.web.planning import WebRunPlanningError, WebRunPlanningService

ROOT = Path(__file__).resolve().parents[2]


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def batch_context(tmp_path: Path) -> RuntimeContext:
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
        json.dumps(config, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (tmp_path / "qa-tests/sources/requirements.source.json").write_text(
        "{}\n",
        encoding="utf-8",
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
    risk: Literal["readonly", "mutating", "destructive"],
    preconditions: tuple[str, ...] = (),
) -> None:
    automation_ref = f"qa-tests/automation/{case_id.casefold()}.web.json"
    now = datetime(2026, 8, 20, tzinfo=UTC)
    case = _with_fingerprint(
        CaseV2(
            case_id=case_id,
            title=f"{case_id} 测试",
            objective=f"验证 {case_id}",
            status="approved",
            priority="P2",
            tags=(),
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
            data_requirements=(),
            steps=(
                CaseStepV2(
                    step_id="verify-page",
                    action=("提交测试记录" if risk == "mutating" else "访问测试页面"),
                    expected_result="页面可访问",
                ),
            ),
            expected_result="页面可访问",
            risk=risk,
            automation_ref=automation_ref,
            metadata=CaseMetadataV2(
                created_at=now,
                updated_at=now,
                generator_version="2.2.0-test",
                content_fingerprint_sha256="0" * 64,
            ),
        )
    )
    case_path = context.workspace_root / f"qa-tests/cases/{case_id}.case.json"
    case_path.write_bytes(_case_bytes(case))
    automation = {
        "schema": "qa-auto.web/v1",
        "version": 1,
        "automation_id": f"WEB-{case_id}",
        "case_id": case_id,
        "environment": "local",
        "steps": [
            {
                "step_id": "open-page",
                "action": "navigate",
                "path": f"/{case_id.casefold()}",
                "timeout_ms": 1000,
                "failure_evidence": {"screenshot": True},
            }
        ],
    }
    (context.workspace_root / automation_ref).write_text(
        json.dumps(automation, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def mixed_batch(context: RuntimeContext) -> list[str]:
    definitions: tuple[
        tuple[
            str,
            Literal["readonly", "mutating", "destructive"],
            tuple[str, ...],
        ],
        ...,
    ] = (
        ("CASE-readonly-001", "readonly", ()),
        ("CASE-readonly-002", "readonly", ()),
        ("CASE-mutating-001", "mutating", ()),
        ("CASE-mutating-002", "mutating", ()),
        ("CASE-stateful-001", "readonly", ("内存中已有至少 11 条记录",)),
        ("CASE-destructive-001", "destructive", ()),
    )
    for case_id, risk, preconditions in definitions:
        add_case(
            context,
            case_id,
            risk=risk,
            preconditions=preconditions,
        )
    return [case_id for case_id, _risk, _preconditions in definitions]


def passed_shard_observations(preview: dict[str, object]) -> list[dict[str, object]]:
    plan = cast(dict[str, object], preview["execution_plan"])
    shards = cast(list[dict[str, object]], plan["shards"])
    now = datetime.now(UTC).isoformat()
    return [
        {
            "shard_id": shard["shard_id"],
            "observed_outcome": {
                "status": "passed",
                "started_at": now,
                "finished_at": now,
                "cases": [
                    {
                        "case_id": case_id,
                        "status": "passed",
                        "duration_ms": 10,
                        "steps": [
                            {
                                "step_id": "open-page",
                                "status": "passed",
                                "duration_ms": 10,
                                "current_url": (
                                    f"http://127.0.0.1:4173/{str(case_id).casefold()}"
                                ),
                                "evidence": [],
                            }
                        ],
                    }
                    for case_id in cast(list[str], shard["case_ids"])
                ],
                "error_code": None,
            },
        }
        for shard in shards
    ]


def test_batch_preview_builds_parallel_shards_and_serial_state_wave(
    tmp_path: Path,
) -> None:
    context = batch_context(tmp_path)
    case_ids = mixed_batch(context)
    service = WebRunBatchService(context)

    preview = service.preview(
        "local",
        case_ids=case_ids,
        max_parallel_shards=3,
        target_cases_per_shard=1,
    )

    plan = cast(dict[str, Any], preview["execution_plan"])
    assert plan["parallel_session_count"] == 3
    assert plan["serial_session_count"] == 1
    assert len(cast(list[str], preview["case_ids"])) == 5
    assert preview["browser_execution"] == "awaiting_codex_app_browser_observations"
    excluded = cast(list[dict[str, Any]], preview["excluded"])
    assert any(
        item["case_id"] == "CASE-destructive-001"
        and item["reasons"] == ["destructive_requires_separate_scope"]
        for item in excluded
    )
    shards = cast(list[dict[str, Any]], plan["shards"])
    parallel = [
        shard for shard in shards if shard["execution_mode"] == "parallel"
    ]
    serial = [
        shard for shard in shards if shard["execution_mode"] == "serial"
    ]
    assert {shard["wave"] for shard in parallel} == {1}
    assert serial[0]["wave"] == 2
    assert serial[0]["serialization_reason"] == "controlled_state_setup_required"
    assert list((tmp_path / "qa-tests/runs").iterdir()) == []


def test_batch_records_browser_shards_and_aggregates_one_parent_result(
    tmp_path: Path,
) -> None:
    context = batch_context(tmp_path)
    case_ids = mixed_batch(context)
    child_counter = 0

    def execution_service() -> WebRunExecutionService:
        nonlocal child_counter
        child_counter += 1
        run_id = f"web-run-child-{child_counter:08d}"
        return WebRunExecutionService(
            context,
            run_id_factory=lambda: run_id,
        )

    service = WebRunBatchService(
        context,
        execution_service_factory=execution_service,
        batch_run_id_factory=lambda: "web-run-batch-parent-00000001",
    )
    preview = service.preview(
        "local",
        case_ids=case_ids,
        max_parallel_shards=3,
        target_cases_per_shard=1,
    )

    with pytest.raises(WebRunBatchError, match="AUTHORIZATION_REQUIRED"):
        run(
            service.execute(
                preview_id=str(preview["preview_id"]),
                scope_digest=str(preview["scope_digest"]),
                confirmed=False,
                observed_shards=passed_shard_observations(preview),
            )
        )
    assert list((tmp_path / "qa-tests/runs").iterdir()) == []

    result = run(
        service.execute(
            preview_id=str(preview["preview_id"]),
            scope_digest=str(preview["scope_digest"]),
            confirmed=True,
            observed_shards=passed_shard_observations(preview),
        )
    )

    assert result["status"] == "passed"
    assert result["totals"] == {
        "total": 5,
        "passed": 5,
        "failed": 0,
        "error": 0,
        "skipped": 0,
        "cancelled": 0,
    }
    assert len(result["child_runs"]) == 4

    loaded = execution_service().load_terminal_result(str(result["run_id"]))
    assert [case.case_id for case in loaded.outcome.cases] == sorted(case_ids[:-1])

    reporting = V2ReportingService(context)
    report_preview = reporting.preview_report(str(result["run_id"]))
    report = reporting.apply_report(
        preview_id=str(report_preview["preview_id"]),
        scope_digest=str(report_preview["scope_digest"]),
        confirmed=True,
    )
    assert len(cast(list[object], report["reports"])) == 4


def test_batch_execute_rejects_changed_child_scope_before_starting_browser(
    tmp_path: Path,
) -> None:
    context = batch_context(tmp_path)
    case_ids = mixed_batch(context)
    service = WebRunBatchService(
        context,
        execution_service_factory=lambda: WebRunExecutionService(
            context,
            run_id_factory=lambda: "web-run-child-never-started",
        ),
    )
    preview = service.preview("local", case_ids=case_ids)
    automation = tmp_path / "qa-tests/automation/case-readonly-001.web.json"
    automation.write_text(automation.read_text(encoding="utf-8") + "\n", encoding="utf-8")

    with pytest.raises(WebRunBatchError, match="SCOPE_MISMATCH"):
        run(
            service.execute(
                preview_id=str(preview["preview_id"]),
                scope_digest=str(preview["scope_digest"]),
                confirmed=True,
                observed_shards=passed_shard_observations(preview),
            )
        )

    assert list((tmp_path / "qa-tests/runs").iterdir()) == []


def test_local_browser_surface_is_not_supported(tmp_path: Path) -> None:
    context = batch_context(tmp_path)
    add_case(context, "CASE-serial-001", risk="readonly")
    planning = WebRunPlanningService(context)

    with pytest.raises(WebRunPlanningError, match="VALIDATION_FAILED"):
        planning.preview(
            "local",
            case_ids=["CASE-serial-001"],
            execution_surface=cast(Any, "local_browser"),
        )
