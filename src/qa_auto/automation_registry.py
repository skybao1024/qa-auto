from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from qa_auto.api.validation import (
    ApiAutomationError,
    ApiAutomationService,
    ApiValidationIssue,
    CompiledApiPlan,
)
from qa_auto.runtime import RuntimeContext
from qa_auto.web.validation import (
    CompiledWebPlan,
    WebAutomationError,
    WebAutomationService,
    WebValidationIssue,
)

AutomationLane = Literal["web", "api"]
CompiledAutomationPlan = CompiledWebPlan | CompiledApiPlan
AutomationIssue = WebValidationIssue | ApiValidationIssue


class AutomationRegistryError(ValueError):
    def __init__(self, code: str, message: str, *, recovery: str) -> None:
        super().__init__(f"{code}: {message} Recovery: {recovery}")
        self.code = code
        self.message = message
        self.recovery = recovery


@dataclass(frozen=True)
class AutomationValidationResult:
    valid: bool
    lane: AutomationLane | None
    case_id: str | None
    environment: str | None
    issues: tuple[AutomationIssue, ...]


class AutomationRegistry:
    """Dispatch declarative assets without widening either frozen lane contract."""

    def __init__(self, context: RuntimeContext) -> None:
        self.web = WebAutomationService(context)
        self.api = ApiAutomationService(context)

    def validate(
        self,
        automation: str | dict[str, object],
    ) -> AutomationValidationResult:
        try:
            web = self.web.validate(automation)
        except WebAutomationError:
            web = None
        if web is not None and web.valid:
            return AutomationValidationResult(
                valid=True,
                lane="web",
                case_id=web.case_id,
                environment=web.environment,
                issues=(),
            )
        try:
            api = self.api.validate(automation)
        except ApiAutomationError:
            api = None
        if api is not None and api.valid:
            return AutomationValidationResult(
                valid=True,
                lane="api",
                case_id=api.case_id,
                environment=api.environment,
                issues=(),
            )
        schema = automation.get("schema") if isinstance(automation, dict) else None
        if api is not None and (schema == "qa-auto.api/v1" or any(
            issue.code != "VERSION_UNSUPPORTED" for issue in api.issues
        )):
            lane: AutomationLane | None = "api" if schema == "qa-auto.api/v1" else None
            return AutomationValidationResult(
                valid=False,
                lane=lane,
                case_id=api.case_id,
                environment=api.environment,
                issues=api.issues,
            )
        if web is not None:
            return AutomationValidationResult(
                valid=False,
                lane="web" if schema == "qa-auto.web/v1" else None,
                case_id=web.case_id,
                environment=web.environment,
                issues=web.issues,
            )
        raise AutomationRegistryError(
            "VALIDATION_FAILED",
            "the automation asset could not be read safely",
            recovery="repair the workspace-owned declarative asset and retry",
        )

    def compile(self, automation: str | dict[str, object]) -> CompiledAutomationPlan:
        try:
            web = self.web.validate(automation)
        except WebAutomationError:
            web = None
        if web is not None and web.valid:
            return self.web.compile(automation)
        try:
            api = self.api.validate(automation)
        except ApiAutomationError:
            api = None
        if api is not None and api.valid:
            return self.api.compile(automation)
        errors: tuple[WebAutomationError | ApiAutomationError, ...] = ()
        try:
            self.web.compile(automation)
        except WebAutomationError as exc:
            errors += (exc,)
        try:
            self.api.compile(automation)
        except ApiAutomationError as exc:
            errors += (exc,)
        primary = errors[-1] if errors else None
        raise AutomationRegistryError(
            primary.code if primary is not None else "VALIDATION_FAILED",
            "the automation asset matches neither frozen Web v1 nor API v1",
            recovery="repair the declarative asset and generate a fresh preview",
        )


def automation_lane(plan: CompiledAutomationPlan) -> AutomationLane:
    return "api" if isinstance(plan, CompiledApiPlan) else "web"
