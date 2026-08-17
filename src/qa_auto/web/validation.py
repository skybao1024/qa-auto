from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal
from urllib.parse import urljoin

import yaml
from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import ValidationError
from pydantic import BaseModel, ConfigDict, Field

from qa_auto.config_v2 import (
    ConfigV2Error,
    EnvironmentSelectionV2,
    effective_origin,
    select_environment,
)
from qa_auto.runtime import RuntimeContext
from qa_auto.services.case_lifecycle import CaseLifecycleError, load_case_index

MAX_AUTOMATION_BYTES = 1_048_576
ALLOWED_ACTIONS = frozenset(
    {
        "navigate",
        "click",
        "fill",
        "select",
        "check",
        "uncheck",
        "press",
        "wait_for",
        "expect_visible",
        "expect_hidden",
        "expect_text",
        "expect_value",
        "expect_url",
        "screenshot",
    }
)
FORBIDDEN_KEY = re.compile(
    r"(?i)^(?:api[._-]?key|authorization|code|command|cookie|client[._-]?secret|"
    r"dynamic_import|evaluate|import|javascript|module|password|python|"
    r"refresh[._-]?token|access[._-]?token|auth[._-]?token|script|secret|shell|token)$"
)
FORBIDDEN_CSS = re.compile(r"(?i)(?:javascript:|<script|\bevaluate\b|\bimport\s*\()")
SAFE_CASE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,127}$")
SAFE_ENVIRONMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

WebIssueCode = Literal[
    "VALIDATION_FAILED",
    "VERSION_UNSUPPORTED",
    "ACTION_FORBIDDEN",
    "ORIGIN_DENIED",
]


class WebAutomationError(ValueError):
    def __init__(self, code: WebIssueCode, message: str, *, recovery: str) -> None:
        super().__init__(f"{code}: {message} Recovery: {recovery}")
        self.code = code
        self.message = message
        self.recovery = recovery


class _FrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)


class WebAutomationV1(_FrozenModel):
    schema_name: Literal["qa-auto.web/v1"] = Field(
        alias="schema",
        serialization_alias="schema",
    )
    version: Literal[1]
    automation_id: str
    case_id: str
    environment: str
    steps: tuple[dict[str, object], ...]


class WebValidationIssue(_FrozenModel):
    code: WebIssueCode
    path: str
    message: str
    recoverable: bool = True


class WebValidationResult(_FrozenModel):
    valid: bool
    case_id: str | None
    environment: str | None
    issues: tuple[WebValidationIssue, ...]


@dataclass(frozen=True)
class CompiledWebInstruction:
    step_id: str
    operation: str
    timeout_ms: int
    failure_evidence: dict[str, object]
    arguments: dict[str, object]


@dataclass(frozen=True)
class CompiledWebPlan:
    automation_id: str
    case_id: str
    environment: str
    base_url: str
    allowed_origins: tuple[str, ...]
    instructions: tuple[CompiledWebInstruction, ...]


def _safe_path(parts: tuple[object, ...]) -> str:
    if not parts:
        return "/"
    values = []
    for part in parts:
        value = "".join(character if character.isprintable() else "?" for character in str(part))
        values.append(value.replace("~", "~0").replace("/", "~1")[:128])
    return "/" + "/".join(values)


def _issue(code: WebIssueCode, path: tuple[object, ...], message: str) -> WebValidationIssue:
    return WebValidationIssue(code=code, path=_safe_path(path), message=message)


def _input_issues(
    value: object,
    path: tuple[object, ...] = (),
    *,
    seen: set[int] | None = None,
    depth: int = 0,
) -> list[WebValidationIssue]:
    if depth > 64:
        return [_issue("VALIDATION_FAILED", path, "automation nesting exceeds the limit")]
    tracked = seen if seen is not None else set()
    if isinstance(value, (Mapping, list)):
        identity = id(value)
        if identity in tracked:
            return [
                _issue(
                    "VALIDATION_FAILED",
                    path,
                    "recursive or shared YAML aliases are not supported",
                )
            ]
        tracked.add(identity)
    issues: list[WebValidationIssue] = []
    if isinstance(value, Mapping):
        for key, item in value.items():
            next_path = (*path, key)
            if not isinstance(key, str):
                issues.append(
                    _issue(
                        "VALIDATION_FAILED",
                        next_path,
                        "automation object keys must be strings",
                    )
                )
            elif FORBIDDEN_KEY.fullmatch(key):
                issues.append(
                    _issue(
                        "ACTION_FORBIDDEN",
                        next_path,
                        "executable or secret-value fields are forbidden",
                    )
                )
            issues.extend(
                _input_issues(item, next_path, seen=tracked, depth=depth + 1)
            )
    elif isinstance(value, list):
        for index, item in enumerate(value):
            issues.extend(
                _input_issues(item, (*path, index), seen=tracked, depth=depth + 1)
            )
    return issues


def _load_schema(context: RuntimeContext) -> dict[str, Any]:
    path = context.plugin_root / "contracts" / "qa-auto-v2" / "web.schema.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WebAutomationError(
            "VALIDATION_FAILED",
            "the packaged Web v1 schema is unavailable",
            recovery="reinstall a verified QA Auto plugin package",
        ) from exc
    if not isinstance(value, dict):
        raise WebAutomationError(
            "VALIDATION_FAILED",
            "the packaged Web v1 schema is invalid",
            recovery="reinstall a verified QA Auto plugin package",
        )
    return value


def _schema_issue(error: ValidationError, value: object) -> WebValidationIssue:
    path = tuple(error.absolute_path)
    if path and path[0] in {"schema", "version"}:
        return _issue(
            "VERSION_UNSUPPORTED",
            path,
            "automation must use the frozen qa-auto.web/v1 contract",
        )
    if len(path) >= 3 and path[0] == "steps":
        step = None
        if isinstance(value, Mapping):
            steps = value.get("steps")
            if isinstance(steps, list) and isinstance(path[1], int) and path[1] < len(steps):
                candidate = steps[path[1]]
                if isinstance(candidate, Mapping):
                    step = candidate
        if step is not None and step.get("action") not in ALLOWED_ACTIONS:
            return _issue(
                "ACTION_FORBIDDEN",
                ("steps", path[1], "action"),
                "the Web action is not in the frozen allowlist",
            )
    messages = {
        "additionalProperties": "automation contains an unsupported field",
        "const": "automation value does not match the Web v1 contract",
        "enum": "automation value is outside the allowed set",
        "maxItems": "automation contains too many steps",
        "maxLength": "automation text exceeds the supported limit",
        "minimum": "automation timeout is below the supported minimum",
        "oneOf": "automation step does not match one allowed action shape",
        "pattern": "automation value does not match the required safe format",
        "required": "automation is missing a required field",
        "type": "automation value has the wrong type",
    }
    return _issue(
        "VALIDATION_FAILED",
        path,
        messages.get(str(error.validator), "automation does not match Web v1"),
    )


def _origin_issues(
    value: object,
    environment: EnvironmentSelectionV2 | None,
) -> list[WebValidationIssue]:
    if not isinstance(value, Mapping):
        return []
    steps = value.get("steps")
    if not isinstance(steps, list):
        return []
    issues: list[WebValidationIssue] = []
    for index, raw_step in enumerate(steps):
        if not isinstance(raw_step, Mapping):
            continue
        action = raw_step.get("action")
        if action not in {"navigate", "expect_url"}:
            continue
        path = raw_step.get("path")
        if (
            not isinstance(path, str)
            or not path.startswith("/")
            or path.startswith("//")
            or ".." in PurePosixPath(path).parts
            or any(character.isspace() for character in path)
        ):
            issues.append(
                _issue(
                    "ORIGIN_DENIED",
                    ("steps", index, "path"),
                    "navigation targets must be safe root-relative paths",
                )
            )
            continue
        if environment is not None:
            target = urljoin(environment.base_url, path)
            if effective_origin(target) not in environment.allowed_origins:
                issues.append(
                    _issue(
                        "ORIGIN_DENIED",
                        ("steps", index, "path"),
                        "the resolved navigation Origin is not allowlisted",
                    )
                )
    return issues


def _action_issues(value: object) -> list[WebValidationIssue]:
    if not isinstance(value, Mapping):
        return []
    steps = value.get("steps")
    if not isinstance(steps, list):
        return []
    issues: list[WebValidationIssue] = []
    for index, raw_step in enumerate(steps):
        if not isinstance(raw_step, Mapping):
            continue
        action = raw_step.get("action")
        if isinstance(action, str) and action not in ALLOWED_ACTIONS:
            issues.append(
                _issue(
                    "ACTION_FORBIDDEN",
                    ("steps", index, "action"),
                    "the Web action is not in the frozen allowlist",
                )
            )
        locator = raw_step.get("locator")
        if (
            isinstance(locator, Mapping)
            and locator.get("strategy") == "css"
            and isinstance(locator.get("value"), str)
            and FORBIDDEN_CSS.search(locator["value"])
        ):
            issues.append(
                _issue(
                    "ACTION_FORBIDDEN",
                    ("steps", index, "locator", "value"),
                    "the CSS fallback contains an executable construct",
                )
            )
    return issues


def _automation_path(context: RuntimeContext, reference: str) -> tuple[Path, str]:
    raw = PurePosixPath(reference)
    if (
        "\\" in reference
        or raw.is_absolute()
        or len(raw.parts) < 3
        or raw.parts[:2] != ("qa-tests", "automation")
        or any(part in {"", ".", ".."} for part in raw.parts)
        or raw.suffix.casefold() not in {".json", ".yaml", ".yml"}
    ):
        raise WebAutomationError(
            "VALIDATION_FAILED",
            "automation must be a safe qa-tests/automation JSON or YAML path",
            recovery="select a workspace-owned declarative Web v1 asset",
        )
    unresolved = context.workspace_root.joinpath(*raw.parts)
    if unresolved.is_symlink():
        raise WebAutomationError(
            "VALIDATION_FAILED",
            "symbolic-link automation assets are not allowed",
            recovery="replace the link with a workspace-owned regular file",
        )
    try:
        path = unresolved.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise WebAutomationError(
            "VALIDATION_FAILED",
            "the selected automation asset does not exist",
            recovery="select an existing workspace-owned declarative asset",
        ) from exc
    if not path.is_relative_to(context.workspace_root) or not path.is_file():
        raise WebAutomationError(
            "VALIDATION_FAILED",
            "the selected automation asset escaped workspace_root",
            recovery="select a regular asset inside qa-tests/automation",
        )
    return path, raw.as_posix()


def _read_automation(path: Path) -> object:
    try:
        if path.stat().st_size > MAX_AUTOMATION_BYTES:
            raise WebAutomationError(
                "VALIDATION_FAILED",
                "the automation asset exceeds the 1 MiB limit",
                recovery="split it into bounded declarative assets",
            )
        text = path.read_text(encoding="utf-8")
        return json.loads(text) if path.suffix.casefold() == ".json" else yaml.safe_load(text)
    except WebAutomationError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError, yaml.YAMLError) as exc:
        raise WebAutomationError(
            "VALIDATION_FAILED",
            "the automation asset is not valid bounded UTF-8 JSON or YAML",
            recovery="repair the declarative asset and retry",
        ) from exc


class WebAutomationService:
    def __init__(self, context: RuntimeContext) -> None:
        self.context = context

    def _resolve_input(
        self,
        automation: str | dict[str, object],
    ) -> tuple[object, str | None]:
        if isinstance(automation, str):
            path, reference = _automation_path(self.context, automation)
            return _read_automation(path), reference
        return automation, None

    def validate(
        self,
        automation: str | dict[str, object],
    ) -> WebValidationResult:
        value, reference = self._resolve_input(automation)
        return self._validate_resolved(value, reference)

    def _validate_resolved(
        self,
        value: object,
        reference: str | None,
    ) -> WebValidationResult:
        issues = _input_issues(value)
        issues.extend(_action_issues(value))
        try:
            encoded = json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")
        except (RecursionError, TypeError, ValueError):
            encoded = b""
            issues.append(
                _issue("VALIDATION_FAILED", (), "automation must be finite JSON-compatible data")
            )
        if len(encoded) > MAX_AUTOMATION_BYTES:
            issues.append(
                _issue("VALIDATION_FAILED", (), "automation exceeds the 1 MiB input limit")
            )

        schema = _load_schema(self.context)
        try:
            schema_errors = sorted(
                Draft202012Validator(schema, format_checker=FormatChecker()).iter_errors(value),
                key=lambda error: (_safe_path(tuple(error.absolute_path)), str(error.validator)),
            )
        except (RecursionError, TypeError, ValueError):
            schema_errors = []
        issues.extend(_schema_issue(error, value) for error in schema_errors)

        case_id = value.get("case_id") if isinstance(value, Mapping) else None
        environment_name = value.get("environment") if isinstance(value, Mapping) else None
        safe_case_id = (
            case_id
            if isinstance(case_id, str) and SAFE_CASE_ID.fullmatch(case_id)
            else None
        )
        safe_environment = (
            environment_name
            if isinstance(environment_name, str)
            and SAFE_ENVIRONMENT.fullmatch(environment_name)
            else None
        )

        environment: EnvironmentSelectionV2 | None = None
        if safe_environment is not None:
            try:
                environment = select_environment(self.context, safe_environment)
            except ConfigV2Error:
                issues.append(
                    _issue(
                        "ORIGIN_DENIED",
                        ("environment",),
                        "the target environment is not available under valid exact-Origin config",
                    )
                )
        issues.extend(_origin_issues(value, environment))

        if safe_case_id is not None:
            try:
                current = load_case_index(self.context).get(safe_case_id)
            except CaseLifecycleError:
                current = None
                issues.append(
                    _issue(
                        "VALIDATION_FAILED",
                        ("case_id",),
                        "the workspace Case v2 index is unavailable",
                    )
                )
            if current is None and not any(issue.path == "/case_id" for issue in issues):
                issues.append(
                    _issue(
                        "VALIDATION_FAILED",
                        ("case_id",),
                        "the referenced Case v2 asset does not exist",
                    )
                )
            elif current is not None and reference is not None:
                case = current[0]
                if case.automation_ref != reference:
                    issues.append(
                        _issue(
                            "VALIDATION_FAILED",
                            ("case_id",),
                            "the Case v2 automation_ref does not match the selected asset",
                        )
                    )

        if isinstance(value, Mapping):
            raw_steps = value.get("steps")
            if isinstance(raw_steps, list):
                step_ids = [
                    step.get("step_id")
                    for step in raw_steps
                    if isinstance(step, Mapping) and isinstance(step.get("step_id"), str)
                ]
                if len(step_ids) != len(set(step_ids)):
                    issues.append(
                        _issue(
                            "VALIDATION_FAILED",
                            ("steps",),
                            "automation step IDs must be unique",
                        )
                    )

        unique = {(item.code, item.path, item.message): item for item in issues}
        ordered = tuple(
            sorted(unique.values(), key=lambda item: (item.path, item.code, item.message))
        )
        return WebValidationResult(
            valid=not ordered,
            case_id=safe_case_id,
            environment=safe_environment,
            issues=ordered,
        )

    def compile(
        self,
        automation: str | dict[str, object],
    ) -> CompiledWebPlan:
        value, reference = self._resolve_input(automation)
        result = self._validate_resolved(value, reference)
        if not result.valid:
            priority = {
                "ACTION_FORBIDDEN": 0,
                "ORIGIN_DENIED": 1,
                "VERSION_UNSUPPORTED": 2,
                "VALIDATION_FAILED": 3,
            }
            primary = min(result.issues, key=lambda issue: priority[issue.code])
            raise WebAutomationError(
                primary.code,
                "automation did not pass strict Web v1 validation",
                recovery="resolve every stable validation issue before compilation",
            )
        model = WebAutomationV1.model_validate(value)
        environment = select_environment(self.context, model.environment)
        instructions: list[CompiledWebInstruction] = []
        for step in model.steps:
            step_id = step["step_id"]
            operation = step["action"]
            timeout_ms = step["timeout_ms"]
            failure_evidence = step["failure_evidence"]
            if (
                not isinstance(step_id, str)
                or not isinstance(operation, str)
                or not isinstance(timeout_ms, int)
                or not isinstance(failure_evidence, dict)
            ):
                raise WebAutomationError(
                    "VALIDATION_FAILED",
                    "validated automation could not be compiled deterministically",
                    recovery="repair the Web v1 asset and retry",
                )
            arguments = {
                key: item
                for key, item in step.items()
                if key not in {"step_id", "action", "timeout_ms", "failure_evidence"}
            }
            if operation in {"navigate", "expect_url"}:
                path = arguments.get("path")
                if isinstance(path, str):
                    arguments["url"] = urljoin(environment.base_url, path)
                    del arguments["path"]
            instructions.append(
                CompiledWebInstruction(
                    step_id=step_id,
                    operation=operation,
                    timeout_ms=timeout_ms,
                    failure_evidence=dict(failure_evidence),
                    arguments=arguments,
                )
            )
        return CompiledWebPlan(
            automation_id=model.automation_id,
            case_id=model.case_id,
            environment=model.environment,
            base_url=environment.base_url,
            allowed_origins=environment.allowed_origins,
            instructions=tuple(instructions),
        )
