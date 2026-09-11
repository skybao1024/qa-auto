from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from qa_auto.api.validation import (
    ApiAutomationService,
    ApiValidationResult,
    required_api_risk,
)
from qa_auto.automation_registry import AutomationRegistry, AutomationValidationResult
from qa_auto.cases.v2_models import CaseV2
from qa_auto.config_v2 import ConfigV2Error, select_environment
from qa_auto.runtime import RuntimeContext
from qa_auto.services.case_lifecycle import CaseLifecycleError, load_case_index
from qa_auto.web.validation import MAX_AUTOMATION_BYTES

MAX_GENERATION_PROPOSALS = 200
MAX_PREVIEWS = 128
SAFE_CASE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,127}$")


class WebAutomationGenerationError(ValueError):
    def __init__(self, code: str, message: str, *, recovery: str) -> None:
        super().__init__(f"{code}: {message} Recovery: {recovery}")
        self.code = code
        self.message = message
        self.recovery = recovery


@dataclass(frozen=True)
class _GenerationItem:
    case_id: str
    case_path: str
    observed_case: str
    automation_path: str
    observed_automation: str
    automation_bytes: bytes
    updated_case: CaseV2
    summary: dict[str, object]


@dataclass(frozen=True)
class _GenerationPlan:
    context: RuntimeContext
    environment: str
    observed_config: str
    items: tuple[_GenerationItem, ...]
    conflicts: tuple[dict[str, object], ...]
    preview: dict[str, object]


_PREVIEWS: OrderedDict[tuple[str, str], _GenerationPlan] = OrderedDict()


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


def _case_bytes(case: CaseV2) -> bytes:
    return json.dumps(
        case.model_dump(mode="json", exclude_none=True, by_alias=True),
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
    ).encode("utf-8") + b"\n"


def _automation_bytes(value: dict[str, object]) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
    ).encode("utf-8") + b"\n"


def _with_automation_ref(
    case: CaseV2,
    reference: str,
    now: datetime,
    *,
    risk: str | None = None,
) -> CaseV2:
    metadata = case.metadata.model_copy(update={"updated_at": now})
    updates: dict[str, object] = {"automation_ref": reference, "metadata": metadata}
    if risk is not None:
        updates["risk"] = risk
    updated = case.model_copy(update=updates)
    payload = updated.model_dump(mode="json", exclude_none=True, by_alias=True)
    payload.pop("metadata", None)
    fingerprint = _hash(payload)
    return updated.model_copy(
        update={
            "metadata": metadata.model_copy(
                update={"content_fingerprint_sha256": fingerprint}
            )
        }
    )


def _safe_automation_root(context: RuntimeContext) -> Path:
    unresolved = context.workspace_root / "qa-tests/automation"
    if unresolved.is_symlink():
        raise WebAutomationGenerationError(
            "AUTOMATION_CONFLICT",
            "the automation directory is a symbolic link",
            recovery="replace it with a workspace-owned directory and retry",
        )
    try:
        root = unresolved.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise WebAutomationGenerationError(
            "AUTOMATION_CONFLICT",
            "the initialized automation directory is unavailable",
            recovery="repair the QA Auto workspace and retry",
        ) from exc
    if not root.is_relative_to(context.workspace_root) or not root.is_dir():
        raise WebAutomationGenerationError(
            "AUTOMATION_CONFLICT",
            "the automation directory escaped workspace_root",
            recovery="repair the QA Auto workspace and retry",
        )
    return root


def _remember(key: tuple[str, str], plan: _GenerationPlan) -> None:
    _PREVIEWS[key] = plan
    _PREVIEWS.move_to_end(key)
    while len(_PREVIEWS) > MAX_PREVIEWS:
        _PREVIEWS.popitem(last=False)


def _stage(parent: Path, content: bytes) -> Path:
    descriptor, name = tempfile.mkstemp(prefix=".qa-auto-web-", dir=parent)
    staged = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            descriptor = -1
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
    except OSError:
        staged.unlink(missing_ok=True)
        raise
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    return staged


def _restore_file(path: Path, content: bytes) -> None:
    staged = _stage(path.parent, content)
    try:
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


class AutomationGenerationService:
    def __init__(self, context: RuntimeContext) -> None:
        self.context = context

    def preview(
        self,
        environment: str,
        proposals: list[dict[str, object]],
    ) -> dict[str, object]:
        if not proposals or len(proposals) > MAX_GENERATION_PROPOSALS:
            raise WebAutomationGenerationError(
                "VALIDATION_FAILED",
                "automation proposals must contain between 1 and 200 items",
                recovery="select a bounded non-empty set of approved cases",
            )
        try:
            select_environment(self.context, environment)
        except ConfigV2Error as exc:
            raise WebAutomationGenerationError(
                "ENVIRONMENT_NOT_FOUND",
                "the requested Web environment is not configured",
                recovery="select one configured test environment",
            ) from exc
        try:
            cases = load_case_index(self.context)
        except CaseLifecycleError as exc:
            raise WebAutomationGenerationError(
                "CASE_INDEX_UNAVAILABLE",
                "the Case v2 index is unavailable",
                recovery="repair the reviewed local cases and retry",
            ) from exc
        automation_root = _safe_automation_root(self.context)
        validator = AutomationRegistry(self.context)
        api_validator = ApiAutomationService(self.context)
        now = datetime.now(UTC)
        items: list[_GenerationItem] = []
        conflicts: list[dict[str, object]] = []
        seen_cases: set[str] = set()
        seen_automation_ids: set[str] = set()
        seen_targets: set[str] = set()

        for proposal in proposals:
            try:
                frozen = json.loads(_canonical_bytes(proposal))
            except (RecursionError, TypeError, ValueError) as exc:
                raise WebAutomationGenerationError(
                    "VALIDATION_FAILED",
                    "automation proposals must be finite JSON-compatible objects",
                    recovery="remove unsupported values and retry",
                ) from exc
            if not isinstance(frozen, dict):
                raise WebAutomationGenerationError(
                    "VALIDATION_FAILED",
                    "every automation proposal must be an object",
                    recovery="provide one structured Web v1 or API v1 object per case",
                )
            case_id = frozen.get("case_id")
            automation_id = frozen.get("automation_id")
            if not isinstance(case_id, str) or SAFE_CASE_ID.fullmatch(case_id) is None:
                conflicts.append({"case_id": None, "reason": "case_id_invalid"})
                continue
            if case_id in seen_cases:
                raise WebAutomationGenerationError(
                    "VALIDATION_FAILED",
                    "a case appears more than once in the automation proposal set",
                    recovery="provide exactly one automation proposal per stable case ID",
                )
            seen_cases.add(case_id)
            if isinstance(automation_id, str):
                if automation_id in seen_automation_ids:
                    raise WebAutomationGenerationError(
                        "VALIDATION_FAILED",
                        "an automation ID appears more than once in the proposal set",
                        recovery="use one stable automation ID per proposal",
                    )
                seen_automation_ids.add(automation_id)

            current = cases.get(case_id)
            if current is None:
                conflicts.append({"case_id": case_id, "reason": "case_not_found"})
                continue
            case, case_path = current
            if case.status != "approved":
                conflicts.append({"case_id": case_id, "reason": "case_not_approved"})
                continue
            if case.automation_ref is not None:
                conflicts.append({"case_id": case_id, "reason": "automation_already_linked"})
                continue
            if frozen.get("environment") != environment:
                conflicts.append({"case_id": case_id, "reason": "environment_mismatch"})
                continue

            schema = frozen.get("schema")
            lane = "api" if schema == "qa-auto.api/v1" else "web"
            target_risk = case.risk
            validation: ApiValidationResult | AutomationValidationResult
            if lane == "api":
                required_risk = required_api_risk(frozen)
                risk_order = {"readonly": 0, "mutating": 1, "destructive": 2}
                if risk_order[required_risk] > risk_order[target_risk]:
                    target_risk = required_risk
                validation = api_validator.validate(
                    frozen,
                    case_risk=target_risk,
                )
            else:
                validation = validator.validate(frozen)
            if not validation.valid:
                conflicts.append(
                    {
                        "case_id": case_id,
                        "reason": "automation_invalid",
                        "issues": [
                            issue.model_dump(mode="json") for issue in validation.issues
                        ],
                    }
                )
                continue

            suffix = "api" if lane == "api" else "web"
            relative = f"qa-tests/automation/{case_id.casefold()}.{suffix}.json"
            if relative in seen_targets:
                raise WebAutomationGenerationError(
                    "VALIDATION_FAILED",
                    "case IDs resolve to the same case-insensitive automation target",
                    recovery="use stable case IDs that remain unique when case-folded",
                )
            seen_targets.add(relative)
            target = automation_root / f"{case_id.casefold()}.{suffix}.json"
            observed_automation = _file_hash(target)
            if observed_automation != "absent":
                conflicts.append({"case_id": case_id, "reason": "automation_target_exists"})
                continue
            encoded = _automation_bytes(frozen)
            if len(encoded) > MAX_AUTOMATION_BYTES:
                conflicts.append({"case_id": case_id, "reason": "automation_too_large"})
                continue
            updated_case = _with_automation_ref(
                case,
                relative,
                now,
                risk=target_risk,
            )
            raw_steps = frozen.get("steps")
            actions = (
                [
                    step.get("action")
                    for step in raw_steps
                    if isinstance(step, dict) and isinstance(step.get("action"), str)
                ]
                if isinstance(raw_steps, list)
                else []
            )
            summary: dict[str, object] = {
                "case_id": case_id,
                "title": case.title,
                "lane": lane,
                "risk": target_risk,
                "risk_change": (
                    {"from": case.risk, "to": target_risk}
                    if target_risk != case.risk
                    else None
                ),
                "step_count": len(actions),
                "actions": actions,
            }
            items.append(
                _GenerationItem(
                    case_id=case_id,
                    case_path=case_path.relative_to(self.context.workspace_root).as_posix(),
                    observed_case=_file_hash(case_path),
                    automation_path=relative,
                    observed_automation=observed_automation,
                    automation_bytes=encoded,
                    updated_case=updated_case,
                    summary=summary,
                )
            )

        items.sort(key=lambda item: item.case_id)
        conflicts.sort(key=lambda item: str(item.get("case_id") or ""))
        observed_config = _file_hash(self.context.workspace_root / "qa-auto.yaml")
        scope = {
            "operation": "automation_generation_v1",
            "workspace_root": str(self.context.workspace_root),
            "environment": environment,
            "observed_config": observed_config,
            "items": [
                {
                    "case_id": item.case_id,
                    "case_path": item.case_path,
                    "observed_case": item.observed_case,
                    "automation_path": item.automation_path,
                    "observed_automation": item.observed_automation,
                    "automation_sha256": hashlib.sha256(item.automation_bytes).hexdigest(),
                    "updated_case_sha256": hashlib.sha256(
                        _case_bytes(item.updated_case)
                    ).hexdigest(),
                }
                for item in items
            ],
            "conflicts": conflicts,
        }
        digest = _hash(scope)
        preview: dict[str, object] = {
            "preview_id": f"automation-generation-{digest}",
            "scope_digest": f"sha256:{digest}",
            "environment": environment,
            "cases": [item.summary for item in items],
            "conflicts": conflicts,
            "ready": bool(items) and not conflicts,
            "browser_execution": "not_started",
            "local_write": False,
        }
        plan = _GenerationPlan(
            context=self.context,
            environment=environment,
            observed_config=observed_config,
            items=tuple(items),
            conflicts=tuple(conflicts),
            preview=preview,
        )
        key = (str(self.context.workspace_root), str(preview["preview_id"]))
        _remember(key, plan)
        return preview

    def apply(
        self,
        *,
        preview_id: str,
        scope_digest: str,
        confirmed: bool,
    ) -> dict[str, object]:
        if not confirmed:
            raise WebAutomationGenerationError(
                "AUTHORIZATION_REQUIRED",
                "automation generation apply requires explicit confirmation",
                recovery="review the selected cases and retry with confirmed=true",
            )
        key = (str(self.context.workspace_root), preview_id)
        plan = _PREVIEWS.get(key)
        if plan is None or plan.preview["scope_digest"] != scope_digest:
            raise WebAutomationGenerationError(
                "SCOPE_MISMATCH",
                "the automation generation preview is missing or belongs to another scope",
                recovery="generate and confirm a fresh automation preview",
            )
        if plan.conflicts or not plan.items:
            raise WebAutomationGenerationError(
                "AUTOMATION_CONFLICT",
                "the automation generation preview contains unresolved conflicts",
                recovery="resolve every conflict and generate a fresh preview",
            )
        if _file_hash(self.context.workspace_root / "qa-auto.yaml") != plan.observed_config:
            raise WebAutomationGenerationError(
                "SCOPE_MISMATCH",
                "the environment configuration changed after preview",
                recovery="discard the stale scope and generate a fresh preview",
            )
        for item in plan.items:
            if _file_hash(self.context.workspace_root / item.case_path) != item.observed_case:
                raise WebAutomationGenerationError(
                    "SCOPE_MISMATCH",
                    "a selected Case v2 asset changed after preview",
                    recovery="discard the stale scope and generate a fresh preview",
                )
            if (
                _file_hash(self.context.workspace_root / item.automation_path)
                != item.observed_automation
            ):
                raise WebAutomationGenerationError(
                    "SCOPE_MISMATCH",
                    "an automation target changed after preview",
                    recovery="discard the stale scope and generate a fresh preview",
                )

        staged_automations: dict[str, Path] = {}
        staged_cases: dict[str, Path] = {}
        originals: dict[str, bytes] = {}
        created: list[Path] = []
        replaced: list[tuple[Path, bytes]] = []
        try:
            for item in plan.items:
                automation_target = self.context.workspace_root / item.automation_path
                case_target = self.context.workspace_root / item.case_path
                originals[item.case_id] = case_target.read_bytes()
                staged_automations[item.case_id] = _stage(
                    automation_target.parent, item.automation_bytes
                )
                staged_cases[item.case_id] = _stage(
                    case_target.parent, _case_bytes(item.updated_case)
                )

            for item in plan.items:
                target = self.context.workspace_root / item.automation_path
                os.link(staged_automations[item.case_id], target)
                created.append(target)
            for item in plan.items:
                target = self.context.workspace_root / item.case_path
                if _file_hash(target) != item.observed_case:
                    raise WebAutomationGenerationError(
                        "SCOPE_MISMATCH",
                        "a selected Case v2 asset changed during apply",
                        recovery="discard the stale scope and generate a fresh preview",
                    )
                os.replace(staged_cases[item.case_id], target)
                replaced.append((target, originals[item.case_id]))
        except WebAutomationGenerationError:
            rollback_failed = False
            for target, content in reversed(replaced):
                try:
                    _restore_file(target, content)
                except OSError:
                    rollback_failed = True
            for target in reversed(created):
                try:
                    target.unlink(missing_ok=True)
                except OSError:
                    rollback_failed = True
            if rollback_failed:
                raise WebAutomationGenerationError(
                    "LOCAL_WRITE_FAILED",
                    "automation generation failed and local rollback was incomplete",
                    recovery="restore the affected local cases from version control or backup",
                ) from None
            raise
        except OSError as exc:
            rollback_failed = False
            for target, content in reversed(replaced):
                try:
                    _restore_file(target, content)
                except OSError:
                    rollback_failed = True
            for target in reversed(created):
                try:
                    target.unlink(missing_ok=True)
                except OSError:
                    rollback_failed = True
            message = (
                "automation generation failed and local rollback was incomplete"
                if rollback_failed
                else "automation generation could not be applied atomically"
            )
            recovery = (
                "restore the affected local cases from version control or backup"
                if rollback_failed
                else "inspect workspace permissions and generate a fresh preview"
            )
            raise WebAutomationGenerationError(
                "LOCAL_WRITE_FAILED", message, recovery=recovery
            ) from exc
        finally:
            for path in (*staged_automations.values(), *staged_cases.values()):
                path.unlink(missing_ok=True)

        _PREVIEWS.pop(key, None)
        linked = [item.case_id for item in plan.items]
        return {
            "operation_id": (
                "automation-generation-"
                f"{scope_digest.removeprefix('sha256:')}"
            ),
            "scope_digest": scope_digest,
            "environment": plan.environment,
            "linked": linked,
            "generated_count": len(linked),
            "browser_execution": "not_started",
        }


# Backward-compatible import used by existing MCP and callers. The service now accepts
# both frozen Web v1 and API v1 proposals in one final-confirmation batch.
WebAutomationGenerationService = AutomationGenerationService
