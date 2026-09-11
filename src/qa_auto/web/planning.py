from __future__ import annotations

import hashlib
import json
import os
import re
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, cast

from qa_auto.automation_registry import (
    AutomationRegistry,
    AutomationRegistryError,
    automation_lane,
)
from qa_auto.cases.v2_models import CaseV2
from qa_auto.config_v2 import ConfigV2Error, load_config_model, select_environment
from qa_auto.runtime import RuntimeContext
from qa_auto.services.case_lifecycle import CaseLifecycleError, load_case_index
from qa_auto.web.readiness import missing_automation_reasons

MAX_PREVIEWS = 128
PREVIEW_LIFETIME = timedelta(minutes=15)
SAFE_CASE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,127}$")
SAFE_TAG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SAFE_BATCH_ID = re.compile(r"^web-batch-[A-Za-z0-9][A-Za-z0-9._-]{7,119}$")
SAFE_SHARD_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,127}$")
Priorities = Literal["P0", "P1", "P2", "P3"]
Risk = Literal["readonly", "mutating", "destructive"]
WebExecutionSurface = Literal["codex_in_app_browser"]
PlanningErrorCode = Literal[
    "VALIDATION_FAILED",
    "ENVIRONMENT_NOT_FOUND",
    "CASE_INDEX_UNAVAILABLE",
    "NO_RUNNABLE_CASES",
    "ORIGIN_DENIED",
    "RISK_DENIED",
    "SCOPE_MISMATCH",
]


class WebRunPlanningError(ValueError):
    def __init__(self, code: PlanningErrorCode, message: str, *, recovery: str) -> None:
        super().__init__(f"{code}: {message} Recovery: {recovery}")
        self.code = code
        self.message = message
        self.recovery = recovery


@dataclass(frozen=True)
class _RunnableCase:
    case: CaseV2
    case_path: str
    case_hash: str
    automation_path: str
    automation_hash: str
    step_count: int
    lane: Literal["web", "api"]


@dataclass(frozen=True)
class _RunPreview:
    context: RuntimeContext
    preview_id: str
    scope_digest: str
    expires_at: datetime
    observations: tuple[tuple[str, str], ...]
    scope: dict[str, object]
    response: dict[str, object]


_PREVIEWS: OrderedDict[tuple[str, str], _RunPreview] = OrderedDict()


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _hash(value: object) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _file_hash(path: Path) -> str:
    if not os.path.lexists(path):
        return "absent"
    if path.is_symlink() or not path.is_file():
        return "unsafe"
    try:
        return f"sha256:{hashlib.sha256(path.read_bytes()).hexdigest()}"
    except OSError:
        return "unreadable"


def _remember(key: tuple[str, str], plan: _RunPreview) -> None:
    _PREVIEWS[key] = plan
    _PREVIEWS.move_to_end(key)
    while len(_PREVIEWS) > MAX_PREVIEWS:
        _PREVIEWS.popitem(last=False)


def _filters(
    config_priorities: tuple[Priorities, ...],
    config_tags: tuple[str, ...],
    *,
    tags: list[str] | None,
    priorities: list[str] | None,
    case_ids: list[str] | None,
) -> tuple[tuple[str, ...], tuple[Priorities, ...], tuple[str, ...] | None]:
    selected_tags = tuple(config_tags if tags is None else tags)
    if (
        len(selected_tags) != len(set(selected_tags))
        or any(SAFE_TAG.fullmatch(tag) is None for tag in selected_tags)
    ):
        raise WebRunPlanningError(
            "VALIDATION_FAILED",
            "tags must be unique frozen Case v2 tag values",
            recovery="use unique safe tags from local approved cases",
        )
    raw_priorities = tuple(config_priorities if priorities is None else priorities)
    if (
        not raw_priorities
        or len(raw_priorities) != len(set(raw_priorities))
        or any(item not in {"P0", "P1", "P2", "P3"} for item in raw_priorities)
    ):
        raise WebRunPlanningError(
            "VALIDATION_FAILED",
            "priorities must be a non-empty unique subset of P0 through P3",
            recovery="select one or more frozen Case v2 priorities",
        )
    selected_priorities = cast(tuple[Priorities, ...], raw_priorities)
    selected_case_ids = None if case_ids is None else tuple(case_ids)
    if selected_case_ids is not None and (
        not selected_case_ids
        or len(selected_case_ids) != len(set(selected_case_ids))
        or any(SAFE_CASE_ID.fullmatch(item) is None for item in selected_case_ids)
    ):
        raise WebRunPlanningError(
            "VALIDATION_FAILED",
            "case_ids must be a non-empty unique list of stable Case v2 IDs",
            recovery="select known stable case IDs from discovery",
        )
    return selected_tags, selected_priorities, selected_case_ids


def _risk(cases: tuple[_RunnableCase, ...]) -> Risk:
    order: dict[Risk, int] = {"readonly": 0, "mutating": 1, "destructive": 2}
    return max((item.case.risk for item in cases), key=order.__getitem__)


class WebRunPlanningService:
    def __init__(
        self,
        context: RuntimeContext,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.context = context
        self.clock = clock or (lambda: datetime.now(UTC))
        self.automations = AutomationRegistry(context)

    def _discover_records(
        self,
        environment: str,
        *,
        tags: list[str] | None,
        priorities: list[str] | None,
        case_ids: list[str] | None,
    ) -> tuple[
        tuple[_RunnableCase, ...],
        list[dict[str, object]],
        dict[str, object],
    ]:
        try:
            config = load_config_model(self.context)
            select_environment(self.context, environment)
        except ConfigV2Error as exc:
            raise WebRunPlanningError(
                "ENVIRONMENT_NOT_FOUND",
                "the requested environment is unavailable under valid config v2",
                recovery="select one configured exact-Origin Web environment",
            ) from exc
        selected_tags, selected_priorities, selected_case_ids = _filters(
            config.cases.priorities,
            config.cases.default_tags,
            tags=tags,
            priorities=priorities,
            case_ids=case_ids,
        )
        try:
            index = load_case_index(self.context)
        except CaseLifecycleError as exc:
            raise WebRunPlanningError(
                "CASE_INDEX_UNAVAILABLE",
                "the strict Case v2 index cannot be loaded",
                recovery="repair invalid or duplicate local case assets",
            ) from exc
        if selected_case_ids is not None:
            unknown = sorted(set(selected_case_ids) - set(index))
            if unknown:
                raise WebRunPlanningError(
                    "VALIDATION_FAILED",
                    "one or more selected case IDs do not exist",
                    recovery="refresh discovery and select known Case v2 IDs",
                )
            candidates = sorted(selected_case_ids)
        else:
            candidates = sorted(index)

        selected: list[_RunnableCase] = []
        excluded: list[dict[str, object]] = []
        for case_id in candidates:
            case, case_path = index[case_id]
            reasons: list[str] = []
            if case.status != "approved":
                reasons.append("case_not_approved")
            if case.priority not in selected_priorities:
                reasons.append("priority_filtered")
            if selected_tags and not set(selected_tags).issubset(case.tags):
                reasons.append("tags_filtered")
            if case.automation_ref is None:
                reasons.append("automation_missing")
                reasons.extend(missing_automation_reasons(case))
            if reasons:
                excluded.append({"case_id": case_id, "reasons": sorted(reasons)})
                continue
            assert case.automation_ref is not None
            try:
                validation = self.automations.validate(case.automation_ref)
            except AutomationRegistryError:
                validation = None
            if validation is None or not validation.valid:
                excluded.append({"case_id": case_id, "reasons": ["automation_invalid"]})
                continue
            if validation.environment != environment:
                excluded.append({"case_id": case_id, "reasons": ["environment_mismatch"]})
                continue
            compiled = self.automations.compile(case.automation_ref)
            automation_path = self.context.workspace_root / case.automation_ref
            selected.append(
                _RunnableCase(
                    case=case,
                    case_path=case_path.relative_to(self.context.workspace_root).as_posix(),
                    case_hash=_file_hash(case_path),
                    automation_path=case.automation_ref,
                    automation_hash=_file_hash(automation_path),
                    step_count=len(compiled.instructions),
                    lane=automation_lane(compiled),
                )
            )
        filters: dict[str, object] = {
            "environment": environment,
            "tags": list(selected_tags),
            "priorities": list(selected_priorities),
            "case_ids": None if selected_case_ids is None else list(selected_case_ids),
        }
        return tuple(selected), excluded, filters

    def discover(
        self,
        environment: str,
        *,
        tags: list[str] | None = None,
        priorities: list[str] | None = None,
        case_ids: list[str] | None = None,
    ) -> dict[str, object]:
        selected, excluded, filters = self._discover_records(
            environment,
            tags=tags,
            priorities=priorities,
            case_ids=case_ids,
        )
        return {
            "selected": [item.case.case_id for item in selected],
            "excluded": excluded,
            "filters": filters,
        }

    def preview(
        self,
        environment: str,
        *,
        tags: list[str] | None = None,
        priorities: list[str] | None = None,
        case_ids: list[str] | None = None,
        execution_surface: WebExecutionSurface = "codex_in_app_browser",
        batch_id: str | None = None,
        shard_id: str | None = None,
        batch_max_parallel: int | None = None,
        parallel_safe: bool = False,
    ) -> dict[str, object]:
        if execution_surface != "codex_in_app_browser":
            raise WebRunPlanningError(
                "VALIDATION_FAILED",
                "the requested Web execution surface is unsupported",
                recovery="use the Codex App in-app Browser execution surface",
            )
        batch_values_present = any(
            value is not None for value in (batch_id, shard_id, batch_max_parallel)
        ) or parallel_safe
        if batch_values_present and (
            batch_id is None
            or SAFE_BATCH_ID.fullmatch(batch_id) is None
            or shard_id is None
            or SAFE_SHARD_ID.fullmatch(shard_id) is None
            or isinstance(batch_max_parallel, bool)
            or not isinstance(batch_max_parallel, int)
            or not 1 <= batch_max_parallel <= 16
        ):
            raise WebRunPlanningError(
                "VALIDATION_FAILED",
                "the internal sharded run binding is incomplete or unsupported",
                recovery="generate a fresh Codex App Browser batch preview",
            )
        config_path = self.context.workspace_root / "qa-auto.yaml"
        observed_config = _file_hash(config_path)
        selected, excluded, filters = self._discover_records(
            environment,
            tags=tags,
            priorities=priorities,
            case_ids=case_ids,
        )
        try:
            current_index = load_case_index(self.context)
        except CaseLifecycleError as exc:
            raise WebRunPlanningError(
                "CASE_INDEX_UNAVAILABLE",
                "the Case v2 index changed while the preview was built",
                recovery="repair the index and generate a fresh preview",
            ) from exc
        if _file_hash(config_path) != observed_config or any(
            item.case.case_id not in current_index
            or current_index[item.case.case_id][0] != item.case
            or _file_hash(self.context.workspace_root / item.case_path) != item.case_hash
            or _file_hash(self.context.workspace_root / item.automation_path)
            != item.automation_hash
            for item in selected
        ):
            raise WebRunPlanningError(
                "VALIDATION_FAILED",
                "config, Case v2, or automation assets changed while the preview was built",
                recovery="generate a fresh preview from a stable workspace snapshot",
            )
        if not selected:
            raise WebRunPlanningError(
                "NO_RUNNABLE_CASES",
                "no approved Case v2 assets have valid automation for this exact scope",
                recovery="review discovery exclusions and approve or repair selected assets",
            )
        config = load_config_model(self.context)
        selected_environment = select_environment(self.context, environment)
        risk = _risk(selected)
        explicit_case_scope = filters["case_ids"] is not None
        if (
            risk == "mutating"
            and not selected_environment.safety.allow_mutating
            and not explicit_case_scope
        ):
            raise WebRunPlanningError(
                "RISK_DENIED",
                "automatic selection includes mutating cases while workspace policy disables "
                "their implicit inclusion",
                recovery=(
                    "select the exact approved case IDs under one bounded run request, change "
                    "the public safety policy through config preview/apply, or select "
                    "readonly cases"
                ),
            )
        if risk == "destructive" and selected_environment.safety.destructive_policy == "deny":
            raise WebRunPlanningError(
                "RISK_DENIED",
                "the selected scope is destructive and workspace policy denies it",
                recovery=(
                    "select a non-destructive scope or explicitly revise the public safety policy"
                ),
            )
        now = self.clock().astimezone(UTC)
        expires_at = now + PREVIEW_LIFETIME
        observations = tuple(
            sorted(
                [
                    ("qa-auto.yaml", observed_config),
                    *(
                        (item.case_path, item.case_hash)
                        for item in selected
                    ),
                    *(
                        (item.automation_path, item.automation_hash)
                        for item in selected
                    ),
                ]
            )
        )
        scope: dict[str, object] = {
            "operation": "web_run_v2",
            "workspace_root": str(self.context.workspace_root),
            "created_at": now.isoformat(),
            "expires_at": expires_at.isoformat(),
            "environment": environment,
            "execution_surface": execution_surface,
            "base_url": selected_environment.base_url,
            "origins": list(selected_environment.allowed_origins),
            "risk": risk,
            "filters": filters,
            "cases": [
                {
                    "case_id": item.case.case_id,
                    "case_fingerprint": item.case.metadata.content_fingerprint_sha256,
                    "case_hash": item.case_hash,
                    "automation_ref": item.automation_path,
                    "automation_hash": item.automation_hash,
                    "step_count": item.step_count,
                    "lane": item.lane,
                }
                for item in selected
            ],
            "browser": config.web.browser.model_dump(mode="json"),
            "observations": list(observations),
            "batch": (
                {
                    "batch_id": batch_id,
                    "shard_id": shard_id,
                    "max_parallel": batch_max_parallel,
                    "parallel_safe": parallel_safe,
                }
                if batch_values_present
                else None
            ),
        }
        digest = _hash(scope)
        preview_id = f"web-run-{digest}"
        response: dict[str, object] = {
            "preview_id": preview_id,
            "scope_digest": f"sha256:{digest}",
            "case_ids": [item.case.case_id for item in selected],
            "environment": environment,
            "origins": list(selected_environment.allowed_origins),
            "risk": risk,
            "execution_surface": execution_surface,
            "authorization_required": risk == "destructive"
            or (risk == "mutating" and not explicit_case_scope),
            "expires_at": expires_at.isoformat(),
            "plan": {
                "execution_surface": execution_surface,
                "browser": config.web.browser.model_dump(mode="json"),
                "cases": scope["cases"],
            },
            "excluded": excluded,
            "browser_execution": "not_started",
        }
        plan = _RunPreview(
            context=self.context,
            preview_id=preview_id,
            scope_digest=f"sha256:{digest}",
            expires_at=expires_at,
            observations=observations,
            scope=scope,
            response=response,
        )
        _remember((str(self.context.workspace_root), preview_id), plan)
        return response

    def verify_preview(self, preview_id: str, scope_digest: str) -> dict[str, object]:
        return dict(self.verify_record(preview_id, scope_digest).response)

    def verify_record(self, preview_id: str, scope_digest: str) -> _RunPreview:
        key = (str(self.context.workspace_root), preview_id)
        plan = _PREVIEWS.get(key)
        if plan is None or plan.scope_digest != scope_digest:
            raise WebRunPlanningError(
                "SCOPE_MISMATCH",
                "the Web run preview is missing or belongs to another exact scope",
                recovery="generate a fresh preview in this workspace",
            )
        if self.clock().astimezone(UTC) > plan.expires_at:
            raise WebRunPlanningError(
                "SCOPE_MISMATCH",
                "the Web run preview has expired",
                recovery="generate and review a fresh exact-scope preview",
            )
        if any(
            _file_hash(self.context.workspace_root / relative) != observed
            for relative, observed in plan.observations
        ):
            raise WebRunPlanningError(
                "SCOPE_MISMATCH",
                "config, Case v2, or Web v1 assets changed after preview",
                recovery="discard the stale scope and generate a fresh preview",
            )
        return plan
