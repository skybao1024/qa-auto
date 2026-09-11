from __future__ import annotations

import asyncio
import json
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

import pytest

from qa_auto.runtime import RuntimeContext
from qa_auto.services import case_lifecycle as case_lifecycle_module
from qa_auto.services.case_lifecycle import CaseLifecycleError, CaseLifecycleService

ROOT = Path(__file__).resolve().parents[2]


def run(coro: Coroutine[Any, Any, Any]) -> Any:
    return asyncio.run(coro)


def bundle_service(tmp_path: Path) -> CaseLifecycleService:
    for relative in (
        ".qa-auto",
        "qa-tests/cases",
        "qa-tests/sources",
    ):
        (tmp_path / relative).mkdir(parents=True, exist_ok=True)
    return CaseLifecycleService(
        RuntimeContext(
            plugin_root=ROOT,
            workspace_root=tmp_path,
            state_root=tmp_path / ".qa-auto",
        )
    )


def write_requirement(path: Path, *, second_expected: str = "显示错误提示") -> None:
    path.write_text(
        """# 登录需求

## 验收场景

| 场景编号 | 场景 | 前置条件 | 操作概要 | 预期结果 |
| --- | --- | --- | --- | --- |
| AC-001 | 正常登录 | 已有有效账号 | 输入正确凭据并提交 | 进入首页 |
| AC-002 | 密码错误 | 已有有效账号 | 输入错误密码并提交 | """
        + second_expected
        + " |\n",
        encoding="utf-8",
    )


def write_duplicate_requirement(path: Path) -> None:
    path.write_text(
        """# 登录需求

| 场景编号 | 场景 | 前置条件 | 操作概要 | 预期结果 |
| --- | --- | --- | --- | --- |
| AC-001 | 正常登录 | 已有有效账号 | 输入正确凭据并提交 | 进入首页 |
| AC-099 | 正常登录 | 已有有效账号 | 输入正确凭据并提交 | 进入首页 |
""",
        encoding="utf-8",
    )


def write_readonly_requirement(path: Path) -> None:
    path.write_text(
        """# 查询需求

| 场景编号 | 场景 | 前置条件 | 操作概要 | 预期结果 |
| --- | --- | --- | --- | --- |
| QUERY-001 | 查询场景一 | 服务可用 | 查询页面一 | 页面一可见 |
| QUERY-002 | 查询场景二 | 服务可用 | 查询页面二 | 页面二可见 |
| QUERY-003 | 查询场景三 | 服务可用 | 查询页面三 | 页面三可见 |
| QUERY-004 | 查询场景四 | 服务可用 | 查询页面四 | 页面四可见 |
| QUERY-005 | 查询场景五 | 服务可用 | 查询页面五 | 页面五可见 |
| QUERY-006 | 查询场景六 | 服务可用 | 查询页面六 | 页面六可见 |
| QUERY-007 | 查询场景七 | 服务可用 | 查询页面七 | 页面七可见 |
""",
        encoding="utf-8",
    )


def write_requirement_rows(path: Path) -> None:
    path.write_text(
        """# 搜索需求

| 需求编号 | 需求描述 | 验收标准 |
| --- | --- | --- |
| SEARCH-001 | 用户可以按名称查询记录 | 返回名称匹配的记录 |
| SEARCH-002 | 无匹配记录时显示空状态 | 页面显示没有匹配结果 |
| SEARCH-003 | 查询词保留首尾空格时先清理 | 使用清理后的查询词返回结果 |
""",
        encoding="utf-8",
    )


def write_mixed_risk_requirement(path: Path) -> None:
    path.write_text(
        """# 混合风险需求

| 场景编号 | 场景 | 前置条件 | 操作概要 | 预期结果 |
| --- | --- | --- | --- | --- |
| STATE-001 | 列表上限 | 内存中已有至少 11 条记录 | 查询列表 | 最多显示 10 条 |
| MUTATE-001 | 新增记录 | 服务可用 | 提交一条有效记录 | 创建成功 |
| OPS-001 | 服务自恢复 | 具备运维权限 | 终止应用进程 | 服务自动恢复 |
""",
        encoding="utf-8",
    )


def read_source_id(service: CaseLifecycleService) -> str:
    source = run(service.read_requirement_source("requirements.md"))
    source_id = source["source_id"]
    assert isinstance(source_id, str)
    return source_id


def test_case_bundle_uses_one_confirmation_and_writes_approved_cases(
    tmp_path: Path,
) -> None:
    service = bundle_service(tmp_path)
    write_requirement(tmp_path / "requirements.md")

    preview = run(service.preview_bundle(read_source_id(service)))

    assert preview["ready"] is True
    assert preview["confirmation_required"] is True
    assert len(preview["candidates"]) == 2
    assert {case["status"] for case in preview["candidates"]} == {"approved"}
    assert len(preview["approvals"]) == 2
    assert preview["duplicate_groups"] == []
    assert preview["generation_summary"] == {
        "mode": "acceptance_scenarios",
        "source_item_count": 2,
        "candidate_count": 2,
        "complete_source_coverage": True,
        "review_warning": None,
    }
    assert preview["execution_plan"]["shard_count"] == 1
    assert preview["execution_plan"]["parallel_session_count"] == 1
    assert preview["execution_plan"]["serial_session_count"] == 0

    with pytest.raises(CaseLifecycleError, match="AUTHORIZATION_REQUIRED"):
        run(
            service.apply_bundle(
                preview_id=str(preview["preview_id"]),
                scope_digest=str(preview["scope_digest"]),
                confirmed=False,
            )
        )
    assert list((tmp_path / "qa-tests/cases").iterdir()) == []

    result = run(
        service.apply_bundle(
            preview_id=str(preview["preview_id"]),
            scope_digest=str(preview["scope_digest"]),
            confirmed=True,
        )
    )

    assert len(result["created"]) == 2
    assert set(result["approved"]) == set(result["created"])
    assert result["execution_plan"] == preview["execution_plan"]
    assert result["generation_summary"] == preview["generation_summary"]
    persisted = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted((tmp_path / "qa-tests/cases").glob("*.case.json"))
    ]
    assert len(persisted) == 2
    assert {case["status"] for case in persisted} == {"approved"}
    assert service.find_duplicates()["groups"] == []


def test_case_bundle_is_idempotent_for_unchanged_approved_cases(tmp_path: Path) -> None:
    service = bundle_service(tmp_path)
    write_requirement(tmp_path / "requirements.md")
    first = run(service.preview_bundle(read_source_id(service)))
    run(
        service.apply_bundle(
            preview_id=str(first["preview_id"]),
            scope_digest=str(first["scope_digest"]),
            confirmed=True,
        )
    )
    before = {
        path.name: path.read_bytes()
        for path in (tmp_path / "qa-tests/cases").glob("*.case.json")
    }

    second = run(service.preview_bundle(read_source_id(service)))

    assert second["ready"] is True
    assert second["approvals"] == []
    assert len(second["unchanged"]) == 2
    result = run(
        service.apply_bundle(
            preview_id=str(second["preview_id"]),
            scope_digest=str(second["scope_digest"]),
            confirmed=True,
        )
    )
    assert len(result["unchanged"]) == 2
    after = {
        path.name: path.read_bytes()
        for path in (tmp_path / "qa-tests/cases").glob("*.case.json")
    }
    assert after == before


def test_case_bundle_rejects_source_change_after_final_preview(tmp_path: Path) -> None:
    service = bundle_service(tmp_path)
    requirement = tmp_path / "requirements.md"
    write_requirement(requirement)
    preview = run(service.preview_bundle(read_source_id(service)))
    write_requirement(requirement, second_expected="账号保持在登录页")

    with pytest.raises(CaseLifecycleError, match="SCOPE_MISMATCH"):
        run(
            service.apply_bundle(
                preview_id=str(preview["preview_id"]),
                scope_digest=str(preview["scope_digest"]),
                confirmed=True,
            )
        )
    assert list((tmp_path / "qa-tests/cases").iterdir()) == []


def test_case_bundle_preserves_approved_case_when_requirement_changes(
    tmp_path: Path,
) -> None:
    service = bundle_service(tmp_path)
    requirement = tmp_path / "requirements.md"
    write_requirement(requirement)
    first = run(service.preview_bundle(read_source_id(service)))
    run(
        service.apply_bundle(
            preview_id=str(first["preview_id"]),
            scope_digest=str(first["scope_digest"]),
            confirmed=True,
        )
    )
    write_requirement(requirement, second_expected="账号保持在登录页")

    changed = run(service.preview_bundle(read_source_id(service)))

    assert changed["ready"] is False
    assert changed["conflicts"]
    assert len(changed["candidates"]) == 2
    with pytest.raises(CaseLifecycleError, match="CASE_CONFLICT"):
        run(
            service.apply_bundle(
                preview_id=str(changed["preview_id"]),
                scope_digest=str(changed["scope_digest"]),
                confirmed=True,
            )
        )


def test_case_bundle_reports_semantic_duplicates_without_merging(tmp_path: Path) -> None:
    service = bundle_service(tmp_path)
    write_duplicate_requirement(tmp_path / "requirements.md")

    preview = run(service.preview_bundle(read_source_id(service)))

    assert preview["ready"] is True
    assert len(preview["candidates"]) == 2
    assert len(preview["duplicate_groups"]) == 1
    duplicate = preview["duplicate_groups"][0]
    assert len(duplicate["case_ids"]) == 2
    assert duplicate["confidence"] == "high"
    assert duplicate["signals"] == ["semantic_key", "source_fingerprint"]


def test_case_bundle_balances_readonly_cases_across_parallel_sessions(
    tmp_path: Path,
) -> None:
    service = bundle_service(tmp_path)
    write_readonly_requirement(tmp_path / "requirements.md")

    preview = run(
        service.preview_bundle(
            read_source_id(service),
            max_parallel_shards=3,
            target_cases_per_shard=2,
        )
    )

    execution_plan = preview["execution_plan"]
    assert execution_plan["strategy"] == "state_aware_risk_isolated_v1"
    assert execution_plan["shard_count"] == 3
    assert execution_plan["parallel_session_count"] == 3
    assert execution_plan["serial_session_count"] == 0
    shards = execution_plan["shards"]
    assert sorted(shard["case_count"] for shard in shards) == [2, 2, 3]
    assert {shard["execution_mode"] for shard in shards} == {"parallel"}
    assert {shard["wave"] for shard in shards} == {1}
    assert len({case_id for shard in shards for case_id in shard["case_ids"]}) == 7


def test_case_bundle_generates_every_structured_requirement_row(
    tmp_path: Path,
) -> None:
    service = bundle_service(tmp_path)
    write_requirement_rows(tmp_path / "requirements.md")

    preview = run(service.preview_bundle(read_source_id(service)))

    assert len(preview["candidates"]) == 3
    assert preview["generation_summary"] == {
        "mode": "requirement_rows",
        "source_item_count": 3,
        "candidate_count": 3,
        "complete_source_coverage": True,
        "review_warning": None,
    }
    assert {
        source["reference"].rsplit(" / ", maxsplit=1)[-1]
        for case in preview["candidates"]
        for source in case["source_refs"]
    } == {"SEARCH-001", "SEARCH-002", "SEARCH-003"}


def test_case_bundle_serializes_controlled_state_and_destructive_cases(
    tmp_path: Path,
) -> None:
    service = bundle_service(tmp_path)
    write_mixed_risk_requirement(tmp_path / "requirements.md")

    preview = run(service.preview_bundle(read_source_id(service)))

    plan = preview["execution_plan"]
    assert plan["parallel_session_count"] == 1
    assert plan["serial_session_count"] == 2
    parallel = [
        shard for shard in plan["shards"] if shard["execution_mode"] == "parallel"
    ]
    serial = [
        shard for shard in plan["shards"] if shard["execution_mode"] == "serial"
    ]
    assert parallel[0]["risk"] == "mutating"
    assert parallel[0]["isolation_strategy"] == "stable_case_id_test_data_namespace"
    assert [shard["wave"] for shard in serial] == [2, 3]
    assert {shard["serialization_reason"] for shard in serial} == {
        "controlled_state_setup_required",
        "destructive_risk_boundary",
    }
    destructive = next(shard for shard in serial if shard["risk"] == "destructive")
    assert destructive["requires_separate_authorization"] is True


def test_case_bundle_rejects_unbounded_parallelism_without_writes(
    tmp_path: Path,
) -> None:
    service = bundle_service(tmp_path)
    write_readonly_requirement(tmp_path / "requirements.md")

    with pytest.raises(CaseLifecycleError, match="VALIDATION_FAILED"):
        run(
            service.preview_bundle(
                read_source_id(service),
                max_parallel_shards=17,
            )
        )

    assert list((tmp_path / "qa-tests/cases").iterdir()) == []
    assert list((tmp_path / "qa-tests/sources").iterdir()) == []


def test_case_bundle_rolls_back_every_write_when_batch_apply_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = bundle_service(tmp_path)
    write_requirement(tmp_path / "requirements.md")
    preview = run(service.preview_bundle(read_source_id(service)))
    original_atomic_write = case_lifecycle_module._atomic_write
    case_write_count = 0

    def fail_second_case_write(
        context: RuntimeContext,
        target: Path,
        content: bytes,
        *,
        expected: str,
    ) -> None:
        nonlocal case_write_count
        if target.name.endswith(".case.json"):
            case_write_count += 1
            if case_write_count == 2:
                raise CaseLifecycleError(
                    "LOCAL_WRITE_FAILED",
                    "simulated case write failure",
                    recovery="retry from a fresh preview",
                )
        original_atomic_write(context, target, content, expected=expected)

    monkeypatch.setattr(case_lifecycle_module, "_atomic_write", fail_second_case_write)

    with pytest.raises(CaseLifecycleError, match="LOCAL_WRITE_FAILED"):
        run(
            service.apply_bundle(
                preview_id=str(preview["preview_id"]),
                scope_digest=str(preview["scope_digest"]),
                confirmed=True,
            )
        )

    assert list((tmp_path / "qa-tests/cases").iterdir()) == []
    assert list((tmp_path / "qa-tests/sources").iterdir()) == []
    assert not (tmp_path / ".qa-auto/case-generation-ledger.json").exists()
