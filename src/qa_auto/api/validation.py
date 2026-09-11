from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal, cast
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
from qa_auto.web.validation import MAX_AUTOMATION_BYTES

SAFE_CASE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,127}$")
SAFE_ENVIRONMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
CONTROLLED_STATE_PRECONDITION = re.compile(
    r"(?:刚重启|刚重新启动|内存中已有|"
    r"连续.*(?:创建|提交).*(?:多条|\d+\s*(?:条|个|次))|"
    r"(?:已有|存在).*至少\s*\d+\s*(?:条|个).*(?:记录|数据)|"
    r"(?:空数据库|空数据集|初始总数为\s*0)|"
    r"\b(?:freshly\s+restart|seeded\s+with|at\s+least\s+\d+\s+records)\b)",
    re.IGNORECASE,
)
RESET_STATE_PRECONDITION = re.compile(
    r"(?:刚重启|刚重新启动|空数据库|空数据集|初始总数为\s*0|freshly\s+restart)",
    re.IGNORECASE,
)
EXPLICIT_STATE_COUNT = re.compile(
    r"(?:至少|连续[^\d]{0,40})(\d+)\s*(?:条|个|次)", re.IGNORECASE
)
MULTI_STATE_PRECONDITION = re.compile(r"(?:连续.*多条|已有多条|seeded\s+with)", re.IGNORECASE)
API_FORBIDDEN_KEY = re.compile(
    r"(?i)^(?:api[._-]?key|authorization|command|cookie|client[._-]?secret|"
    r"dynamic_import|evaluate|import|javascript|module|password|python|"
    r"refresh[._-]?token|access[._-]?token|auth[._-]?token|script|secret|shell|token)$"
)
MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH"})
DESTRUCTIVE_METHODS = frozenset({"DELETE"})
ApiRisk = Literal["readonly", "mutating", "destructive"]
ApiIssueCode = Literal[
    "VALIDATION_FAILED",
    "VERSION_UNSUPPORTED",
    "ACTION_FORBIDDEN",
    "ORIGIN_DENIED",
    "RISK_DENIED",
    "STATE_SETUP_REQUIRED",
]


class ApiAutomationError(ValueError):
    def __init__(self, code: ApiIssueCode, message: str, *, recovery: str) -> None:
        super().__init__(f"{code}: {message} Recovery: {recovery}")
        self.code = code
        self.message = message
        self.recovery = recovery


class _FrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)


class ApiAutomationV1(_FrozenModel):
    schema_name: Literal["qa-auto.api/v1"] = Field(
        alias="schema", serialization_alias="schema"
    )
    version: Literal[1]
    automation_id: str
    case_id: str
    environment: str
    steps: tuple[dict[str, object], ...]


class ApiValidationIssue(_FrozenModel):
    code: ApiIssueCode
    path: str
    message: str
    recoverable: bool = True


class ApiValidationResult(_FrozenModel):
    valid: bool
    case_id: str | None
    environment: str | None
    required_risk: ApiRisk
    issues: tuple[ApiValidationIssue, ...]


@dataclass(frozen=True)
class CompiledApiInstruction:
    step_id: str
    operation: Literal["request"]
    phase: Literal["setup", "verify"]
    method: str
    url: str
    timeout_ms: int
    failure_evidence: dict[str, object]
    query: dict[str, str | int | float | bool]
    json_body: object | None
    raw_json: str | None
    assertions: tuple[dict[str, object], ...]
    captures: tuple[dict[str, str], ...]


@dataclass(frozen=True)
class CompiledApiPlan:
    automation_id: str
    case_id: str
    environment: str
    base_url: str
    allowed_origins: tuple[str, ...]
    instructions: tuple[CompiledApiInstruction, ...]


def _safe_path(parts: tuple[object, ...]) -> str:
    if not parts:
        return "/"
    values = []
    for part in parts:
        value = "".join(character if character.isprintable() else "?" for character in str(part))
        values.append(value.replace("~", "~0").replace("/", "~1")[:128])
    return "/" + "/".join(values)


def _issue(code: ApiIssueCode, path: tuple[object, ...], message: str) -> ApiValidationIssue:
    return ApiValidationIssue(code=code, path=_safe_path(path), message=message)


def _input_issues(
    value: object,
    path: tuple[object, ...] = (),
    *,
    seen: set[int] | None = None,
    depth: int = 0,
) -> list[ApiValidationIssue]:
    if depth > 64:
        return [_issue("VALIDATION_FAILED", path, "automation nesting exceeds the limit")]
    tracked = seen if seen is not None else set()
    if isinstance(value, (Mapping, list)):
        identity = id(value)
        if identity in tracked:
            return [_issue("VALIDATION_FAILED", path, "recursive YAML aliases are unsupported")]
        tracked.add(identity)
    issues: list[ApiValidationIssue] = []
    if isinstance(value, Mapping):
        for key, item in value.items():
            next_path = (*path, key)
            if not isinstance(key, str):
                issues.append(_issue("VALIDATION_FAILED", next_path, "object keys must be strings"))
            elif API_FORBIDDEN_KEY.fullmatch(key):
                issues.append(
                    _issue(
                        "ACTION_FORBIDDEN",
                        next_path,
                        "executable, credential, or arbitrary authorization fields are forbidden",
                    )
                )
            issues.extend(_input_issues(item, next_path, seen=tracked, depth=depth + 1))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            issues.extend(_input_issues(item, (*path, index), seen=tracked, depth=depth + 1))
    if isinstance(value, (Mapping, list)):
        tracked.discard(id(value))
    return issues


def _load_schema(context: RuntimeContext) -> dict[str, Any]:
    path = context.plugin_root / "contracts/qa-auto-v2/api.schema.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ApiAutomationError(
            "VALIDATION_FAILED",
            "the packaged API v1 schema is unavailable",
            recovery="reinstall a verified QA Auto plugin package",
        ) from exc
    if not isinstance(value, dict):
        raise ApiAutomationError(
            "VALIDATION_FAILED",
            "the packaged API v1 schema is invalid",
            recovery="reinstall a verified QA Auto plugin package",
        )
    return value


def _schema_issue(error: ValidationError) -> ApiValidationIssue:
    path = tuple(error.absolute_path)
    if path and path[0] in {"schema", "version"}:
        return _issue(
            "VERSION_UNSUPPORTED", path, "automation must use the frozen qa-auto.api/v1 contract"
        )
    messages = {
        "additionalProperties": "automation contains an unsupported field",
        "const": "automation value does not match API v1",
        "enum": "automation value is outside the allowed set",
        "maxItems": "automation contains too many items",
        "maxLength": "automation text exceeds the supported limit",
        "minimum": "automation number is below the supported minimum",
        "not": "request body must not define both json and raw_json",
        "oneOf": "assertion does not match one allowed shape",
        "pattern": "automation value does not match the required safe format",
        "required": "automation is missing a required field",
        "type": "automation value has the wrong type",
    }
    return _issue(
        "VALIDATION_FAILED",
        path,
        messages.get(str(error.validator), "automation does not match API v1"),
    )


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
        raise ApiAutomationError(
            "VALIDATION_FAILED",
            "automation must be a safe qa-tests/automation JSON or YAML path",
            recovery="select a workspace-owned declarative API v1 asset",
        )
    unresolved = context.workspace_root.joinpath(*raw.parts)
    if unresolved.is_symlink():
        raise ApiAutomationError(
            "VALIDATION_FAILED",
            "symbolic-link automation assets are not allowed",
            recovery="replace the link with a workspace-owned regular file",
        )
    try:
        path = unresolved.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ApiAutomationError(
            "VALIDATION_FAILED",
            "the selected automation asset does not exist",
            recovery="select an existing workspace-owned declarative asset",
        ) from exc
    if not path.is_relative_to(context.workspace_root) or not path.is_file():
        raise ApiAutomationError(
            "VALIDATION_FAILED",
            "the selected automation asset escaped workspace_root",
            recovery="select a regular asset inside qa-tests/automation",
        )
    return path, raw.as_posix()


def _read_automation(path: Path) -> object:
    try:
        if path.stat().st_size > MAX_AUTOMATION_BYTES:
            raise ApiAutomationError(
                "VALIDATION_FAILED",
                "the automation asset exceeds the 1 MiB limit",
                recovery="split it into bounded declarative assets",
            )
        text = path.read_text(encoding="utf-8")
        return json.loads(text) if path.suffix.casefold() == ".json" else yaml.safe_load(text)
    except ApiAutomationError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError, yaml.YAMLError) as exc:
        raise ApiAutomationError(
            "VALIDATION_FAILED",
            "the automation asset is not valid bounded UTF-8 JSON or YAML",
            recovery="repair the declarative asset and retry",
        ) from exc


def required_api_risk(value: object) -> ApiRisk:
    required: ApiRisk = "readonly"
    if not isinstance(value, Mapping) or not isinstance(value.get("steps"), list):
        return required
    for step in cast(list[object], value["steps"]):
        if not isinstance(step, Mapping):
            continue
        method = step.get("method")
        if method in DESTRUCTIVE_METHODS:
            return "destructive"
        if method in MUTATING_METHODS or step.get("phase") == "setup":
            required = "mutating"
    return required


def _risk_issues(value: object, case_risk: ApiRisk | None) -> list[ApiValidationIssue]:
    required = required_api_risk(value)
    order: dict[ApiRisk, int] = {"readonly": 0, "mutating": 1, "destructive": 2}
    if case_risk is None or order[case_risk] >= order[required]:
        return []
    return [
        _issue(
            "RISK_DENIED",
            ("steps",),
            f"API requests require {required} case risk but the approved case is {case_risk}",
        )
    ]


def _semantic_issues(
    value: object,
    environment: EnvironmentSelectionV2 | None,
    *,
    state_requirement: tuple[Literal["none", "seed", "reset"], int],
) -> list[ApiValidationIssue]:
    if not isinstance(value, Mapping) or not isinstance(value.get("steps"), list):
        return []
    issues: list[ApiValidationIssue] = []
    steps = cast(list[object], value["steps"])
    setup_count = 0
    known_captures: set[str] = set()
    for index, raw_step in enumerate(steps):
        if not isinstance(raw_step, Mapping):
            continue
        phase = raw_step.get("phase")
        method = raw_step.get("method")
        path = raw_step.get("path")
        if phase == "setup":
            setup_count += 1
            if method in {"GET", "HEAD"}:
                issues.append(
                    _issue(
                        "VALIDATION_FAILED",
                        ("steps", index, "phase"),
                        "setup steps must make their state change explicit with a mutating method",
                    )
                )
        if method in {"GET", "HEAD"} and ("json" in raw_step or "raw_json" in raw_step):
            issues.append(
                _issue(
                    "ACTION_FORBIDDEN",
                    ("steps", index),
                    "GET and HEAD requests cannot include a request body",
                )
            )
        assertions = raw_step.get("assertions")
        if isinstance(assertions, list) and not any(
            isinstance(assertion, Mapping) and assertion.get("type") == "status_equals"
            for assertion in assertions
        ):
            issues.append(
                _issue(
                    "VALIDATION_FAILED",
                    ("steps", index, "assertions"),
                    "every request must assert its expected HTTP status",
                )
            )
        if isinstance(assertions, list):
            for assertion_index, assertion in enumerate(assertions):
                if not isinstance(assertion, Mapping) or assertion.get("type") not in {
                    "json_equals_capture",
                    "json_not_equals_capture",
                }:
                    continue
                capture = assertion.get("capture")
                if not isinstance(capture, str) or capture not in known_captures:
                    issues.append(
                        _issue(
                            "VALIDATION_FAILED",
                            ("steps", index, "assertions", assertion_index, "capture"),
                            "capture assertions must reference a unique earlier-step capture",
                        )
                    )
        captures = raw_step.get("captures")
        if isinstance(captures, list):
            for capture_index, capture in enumerate(captures):
                if not isinstance(capture, Mapping) or not isinstance(
                    capture.get("name"), str
                ):
                    continue
                name = cast(str, capture["name"])
                if name in known_captures:
                    issues.append(
                        _issue(
                            "VALIDATION_FAILED",
                            ("steps", index, "captures", capture_index, "name"),
                            "capture names must be unique across the API plan",
                        )
                    )
                known_captures.add(name)
        if isinstance(path, str) and environment is not None:
            target = urljoin(environment.base_url, path)
            if effective_origin(target) not in environment.allowed_origins:
                issues.append(
                    _issue(
                        "ORIGIN_DENIED",
                        ("steps", index, "path"),
                        "the resolved request Origin is not allowlisted",
                    )
                )
    state_kind, minimum_setup_steps = state_requirement
    if state_kind == "reset":
        issues.append(
            _issue(
                "STATE_SETUP_REQUIRED",
                ("steps",),
                "the case requires a reset/restart that the API adapter cannot perform",
            )
        )
    elif state_kind == "seed" and setup_count < minimum_setup_steps:
        issues.append(
            _issue(
                "STATE_SETUP_REQUIRED",
                ("steps",),
                "the case requires at least "
                f"{minimum_setup_steps} explicit mutating setup request(s)",
            )
        )
    return issues


def _state_requirement(preconditions: tuple[str, ...]) -> tuple[
    Literal["none", "seed", "reset"], int
]:
    text = " ".join(preconditions)
    if RESET_STATE_PRECONDITION.search(text):
        return "reset", 0
    if CONTROLLED_STATE_PRECONDITION.search(text) is None:
        return "none", 0
    explicit = [int(match) for match in EXPLICIT_STATE_COUNT.findall(text)]
    if explicit:
        return "seed", max(explicit)
    return "seed", 2 if MULTI_STATE_PRECONDITION.search(text) else 1


class ApiAutomationService:
    def __init__(self, context: RuntimeContext) -> None:
        self.context = context

    def _resolve_input(self, automation: str | dict[str, object]) -> tuple[object, str | None]:
        if isinstance(automation, str):
            path, reference = _automation_path(self.context, automation)
            return _read_automation(path), reference
        return automation, None

    def validate(
        self,
        automation: str | dict[str, object],
        *,
        case_risk: ApiRisk | None = None,
    ) -> ApiValidationResult:
        value, reference = self._resolve_input(automation)
        return self._validate_resolved(value, reference, case_risk=case_risk)

    def _validate_resolved(
        self,
        value: object,
        reference: str | None,
        *,
        case_risk: ApiRisk | None,
    ) -> ApiValidationResult:
        issues = _input_issues(value)
        try:
            encoded = json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")
        except (RecursionError, TypeError, ValueError):
            encoded = b""
            issues.append(_issue("VALIDATION_FAILED", (), "automation must be finite JSON data"))
        if len(encoded) > MAX_AUTOMATION_BYTES:
            issues.append(_issue("VALIDATION_FAILED", (), "automation exceeds the 1 MiB limit"))
        try:
            errors = sorted(
                Draft202012Validator(
                    _load_schema(self.context), format_checker=FormatChecker()
                ).iter_errors(value),
                key=lambda error: (_safe_path(tuple(error.absolute_path)), str(error.validator)),
            )
        except (RecursionError, TypeError, ValueError):
            errors = []
        issues.extend(_schema_issue(error) for error in errors)

        case_id = value.get("case_id") if isinstance(value, Mapping) else None
        environment_name = value.get("environment") if isinstance(value, Mapping) else None
        safe_case_id = (
            case_id if isinstance(case_id, str) and SAFE_CASE_ID.fullmatch(case_id) else None
        )
        safe_environment = (
            environment_name
            if isinstance(environment_name, str) and SAFE_ENVIRONMENT.fullmatch(environment_name)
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
                        "the target environment is unavailable under exact-Origin config",
                    )
                )

        state_requirement: tuple[Literal["none", "seed", "reset"], int] = (
            "none",
            0,
        )
        resolved_case_risk = case_risk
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
                        "VALIDATION_FAILED", ("case_id",), "the referenced Case v2 asset is absent"
                    )
                )
            elif current is not None:
                case = current[0]
                state_requirement = _state_requirement(case.preconditions)
                if resolved_case_risk is None:
                    resolved_case_risk = case.risk
                if reference is not None and case.automation_ref != reference:
                    issues.append(
                        _issue(
                            "VALIDATION_FAILED",
                            ("case_id",),
                            "the Case v2 automation_ref does not match the selected asset",
                        )
                    )

        issues.extend(
            _semantic_issues(
                value,
                environment,
                state_requirement=state_requirement,
            )
        )
        issues.extend(_risk_issues(value, resolved_case_risk))
        if isinstance(value, Mapping) and isinstance(value.get("steps"), list):
            step_ids = [
                step.get("step_id")
                for step in cast(list[object], value["steps"])
                if isinstance(step, Mapping) and isinstance(step.get("step_id"), str)
            ]
            if len(step_ids) != len(set(step_ids)):
                issues.append(
                    _issue("VALIDATION_FAILED", ("steps",), "API step IDs must be unique")
                )
        unique = {(item.code, item.path, item.message): item for item in issues}
        ordered = tuple(
            sorted(unique.values(), key=lambda item: (item.path, item.code, item.message))
        )
        return ApiValidationResult(
            valid=not ordered,
            case_id=safe_case_id,
            environment=safe_environment,
            required_risk=required_api_risk(value),
            issues=ordered,
        )

    def compile(self, automation: str | dict[str, object]) -> CompiledApiPlan:
        value, reference = self._resolve_input(automation)
        result = self._validate_resolved(value, reference, case_risk=None)
        if not result.valid:
            priority = {
                "ACTION_FORBIDDEN": 0,
                "ORIGIN_DENIED": 1,
                "RISK_DENIED": 2,
                "STATE_SETUP_REQUIRED": 3,
                "VERSION_UNSUPPORTED": 4,
                "VALIDATION_FAILED": 5,
            }
            primary = min(result.issues, key=lambda issue: priority[issue.code])
            raise ApiAutomationError(
                primary.code,
                "automation did not pass strict API v1 validation",
                recovery="resolve every stable validation issue before compilation",
            )
        model = ApiAutomationV1.model_validate(value)
        environment = select_environment(self.context, model.environment)
        instructions: list[CompiledApiInstruction] = []
        for step in model.steps:
            query = step.get("query", {})
            assertions = step.get("assertions")
            captures = step.get("captures", [])
            if (
                not isinstance(query, dict)
                or not isinstance(assertions, list)
                or not isinstance(captures, list)
            ):
                raise ApiAutomationError(
                    "VALIDATION_FAILED",
                    "validated API automation could not be compiled deterministically",
                    recovery="repair the API v1 asset and retry",
                )
            instructions.append(
                CompiledApiInstruction(
                    step_id=cast(str, step["step_id"]),
                    operation="request",
                    phase=cast(Literal["setup", "verify"], step["phase"]),
                    method=cast(str, step["method"]),
                    url=urljoin(environment.base_url, cast(str, step["path"])),
                    timeout_ms=cast(int, step["timeout_ms"]),
                    failure_evidence=cast(dict[str, object], step["failure_evidence"]),
                    query=cast(dict[str, str | int | float | bool], query),
                    json_body=step.get("json"),
                    raw_json=cast(str | None, step.get("raw_json")),
                    assertions=tuple(cast(list[dict[str, object]], assertions)),
                    captures=tuple(cast(list[dict[str, str]], captures)),
                )
            )
        return CompiledApiPlan(
            automation_id=model.automation_id,
            case_id=model.case_id,
            environment=model.environment,
            base_url=environment.base_url,
            allowed_origins=environment.allowed_origins,
            instructions=tuple(instructions),
        )
