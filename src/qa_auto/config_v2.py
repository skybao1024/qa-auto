from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import SplitResult, urlsplit, urlunsplit

import yaml
from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import ValidationError
from pydantic import BaseModel, ConfigDict, Field

from qa_auto.runtime import RuntimeContext

MAX_CONFIG_BYTES = 1_048_576
SECRET_KEY_SUFFIX = re.compile(
    r"(?i)(?:api[._-]?key|client[._-]?secret|auth[._-]?token|access[._-]?token|"
    r"refresh[._-]?token|token|password|secret)$"
)


class _ConfigV2Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class WorkspaceConfigV2(_ConfigV2Model):
    public_root: Literal["qa-tests"]
    sources_dir: Literal["qa-tests/sources"]
    cases_dir: Literal["qa-tests/cases"]
    automation_dir: Literal["qa-tests/automation"]
    runs_dir: Literal["qa-tests/runs"]
    handoffs_dir: Literal["qa-tests/handoffs"]
    state_root: Literal[".qa-auto"]
    state_db: Literal[".qa-auto/state.db"]


class WebEnvironmentConfigV2(_ConfigV2Model):
    base_url: str
    allowed_origins: tuple[str, ...]
    auth_state_alias: str | None = None


class BrowserEvidenceConfigV2(_ConfigV2Model):
    screenshot_on_failure: Literal[True]
    trace: Literal["off", "on_failure"]
    video: Literal["off", "on_failure"]


class BrowserConfigV2(_ConfigV2Model):
    engine: Literal["chromium"]
    headless: bool
    default_timeout_ms: int
    evidence: BrowserEvidenceConfigV2


class WebSafetyConfigV2(_ConfigV2Model):
    allow_mutating: bool
    destructive_policy: Literal["deny", "explicit"]
    require_exact_scope_for: tuple[
        Literal["mutating", "destructive", "external_write"], ...
    ]


class WebConfigV2(_ConfigV2Model):
    environments: dict[str, WebEnvironmentConfigV2]
    browser: BrowserConfigV2
    safety: WebSafetyConfigV2


class CasesConfigV2(_ConfigV2Model):
    directory: Literal["qa-tests/cases"]
    default_states: tuple[Literal["approved"], ...]
    default_tags: tuple[str, ...]
    priorities: tuple[Literal["P0", "P1", "P2", "P3"], ...]


class ReportingConfigV2(_ConfigV2Model):
    runs_dir: Literal["qa-tests/runs"]
    formats: tuple[Literal["html", "json", "junit"], ...]
    evidence_dir: Literal["evidence"]
    retention_days: int


class PingCodeBugDefaultsV2(_ConfigV2Model):
    """Human-readable Bug defaults resolved against the live PingCode schema."""

    priority_by_case: dict[Literal["P0", "P1", "P2", "P3"], str] = Field(default_factory=dict)
    severity_by_case: dict[Literal["P0", "P1", "P2", "P3"], str] = Field(default_factory=dict)
    reappear_probability: str | None = None
    assignee_id: str | None = None
    parent_id: str | None = None


class PingCodeConfigV2(_ConfigV2Model):
    base_url: str
    project_id: str
    requirement_work_item_type_id: str | None = None
    bug_work_item_type_id: str | None = None
    field_mappings: dict[str, str]
    bug_defaults: PingCodeBugDefaultsV2 = Field(default_factory=PingCodeBugDefaultsV2)
    live_testhub_sync: Literal[False]
    bug_status_publication: Literal[False]
    attachment_upload: Literal[False]


class SecretAliasesConfigV2(_ConfigV2Model):
    pingcode_credential_alias: str
    browser_auth_aliases: dict[str, str]


class QaAutoConfigV2(_ConfigV2Model):
    version: Literal[2]
    workspace: WorkspaceConfigV2
    web: WebConfigV2
    cases: CasesConfigV2
    reporting: ReportingConfigV2
    pingcode: PingCodeConfigV2
    secrets: SecretAliasesConfigV2


class EnvironmentSelectionV2(_ConfigV2Model):
    name: str
    base_url: str
    allowed_origins: tuple[str, ...]
    auth_state_alias: str | None = None
    browser_auth_alias: str | None = None
    browser: BrowserConfigV2
    safety: WebSafetyConfigV2


class PingCodeLocalConfigV2(_ConfigV2Model):
    base_url: str
    project_id: str
    credential_alias: str
    requirement_work_item_type_id: str | None = None
    bug_work_item_type_id: str | None = None
    field_mappings: dict[str, str]
    bug_defaults: PingCodeBugDefaultsV2 = Field(default_factory=PingCodeBugDefaultsV2)
    live_testhub_sync: Literal[False]
    bug_status_publication: Literal[False]
    attachment_upload: Literal[False]


@dataclass(frozen=True)
class ConfigIssue:
    code: str
    path: str
    message: str
    recoverable: bool = True

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "path": self.path,
            "message": self.message,
            "recoverable": self.recoverable,
        }


class ConfigV2Error(ValueError):
    def __init__(self, code: str, message: str, *, recovery: str) -> None:
        super().__init__(f"{code}: {message} Recovery: {recovery}")
        self.code = code
        self.message = message
        self.recovery = recovery


def _safe_path(parts: Sequence[object]) -> str:
    if not parts:
        return "/"
    safe: list[str] = []
    for value in parts:
        text = str(value)
        text = "".join(character if character.isprintable() else "?" for character in text)
        safe.append(text.replace("~", "~0").replace("/", "~1")[:128])
    return "/" + "/".join(safe)


def _input_issues(
    value: object,
    path: tuple[object, ...] = (),
    *,
    seen: set[int] | None = None,
    depth: int = 0,
) -> list[ConfigIssue]:
    issues: list[ConfigIssue] = []
    tracked = seen if seen is not None else set()
    if depth > 64:
        return [
            ConfigIssue(
                code="VALIDATION_FAILED",
                path=_safe_path(path),
                message="configuration nesting exceeds the supported limit",
            )
        ]
    if isinstance(value, (Mapping, list)):
        identity = id(value)
        if identity in tracked:
            return [
                ConfigIssue(
                    code="VALIDATION_FAILED",
                    path=_safe_path(path),
                    message="recursive or shared YAML aliases are not supported",
                )
            ]
        tracked.add(identity)
    if isinstance(value, Mapping):
        for key, item in value.items():
            next_path = (*path, key)
            if not isinstance(key, str):
                issues.append(
                    ConfigIssue(
                        code="VALIDATION_FAILED",
                        path=_safe_path(next_path),
                        message="configuration object keys must be strings",
                    )
                )
            if SECRET_KEY_SUFFIX.search(str(key)):
                issues.append(
                    ConfigIssue(
                        code="SECRET_VALUE_FORBIDDEN",
                        path=_safe_path(next_path),
                        message="secret-value fields are forbidden; store only a credential alias",
                    )
                )
            issues.extend(_input_issues(item, next_path, seen=tracked, depth=depth + 1))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            issues.extend(
                _input_issues(item, (*path, index), seen=tracked, depth=depth + 1)
            )
    return issues


def _schema_error_code(error: ValidationError) -> str:
    path = tuple(error.absolute_path)
    if path and path[0] == "version":
        return "VERSION_UNSUPPORTED"
    if "web" in path and "environments" in path:
        return "ORIGIN_DENIED"
    return "VALIDATION_FAILED"


def _schema_error_message(error: ValidationError) -> str:
    messages = {
        "additionalProperties": "configuration contains an unsupported field",
        "const": "configuration value does not match the v2 contract",
        "contains": "configuration is missing a required policy value",
        "enum": "configuration value is outside the allowed set",
        "format": "configuration value does not match the required format",
        "maxItems": "configuration contains too many items",
        "maxLength": "configuration value is too long",
        "maxProperties": "configuration contains too many entries",
        "minimum": "configuration value is below the allowed minimum",
        "minItems": "configuration contains too few items",
        "minLength": "configuration value is empty",
        "minProperties": "configuration contains too few entries",
        "pattern": "configuration value does not match the required format",
        "required": "a required configuration field is missing",
        "type": "configuration value has the wrong type",
        "uniqueItems": "configuration items must be unique",
    }
    return messages.get(str(error.validator), "configuration does not match the v2 contract")


def _load_schema(context: RuntimeContext) -> dict[str, Any]:
    path = context.plugin_root / "contracts" / "qa-auto-v2" / "config.schema.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigV2Error(
            "RUNTIME_METADATA_INVALID",
            "the packaged config v2 schema cannot be loaded",
            recovery="reinstall or restore a verified QA Auto plugin package",
        ) from exc
    if not isinstance(value, dict):
        raise ConfigV2Error(
            "RUNTIME_METADATA_INVALID",
            "the packaged config v2 schema is not an object",
            recovery="reinstall or restore a verified QA Auto plugin package",
        )
    return value


def _canonical_netloc(parts: SplitResult) -> str:
    if parts.username is not None or parts.password is not None or parts.hostname is None:
        raise ValueError("URL authority is invalid")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError("URL port is invalid") from exc
    if port is None:
        raise ValueError("URL must include an explicit port")
    hostname = parts.hostname.casefold()
    if ":" in hostname:
        hostname = f"[{hostname}]"
    return f"{hostname}:{port}"


def canonical_origin(value: str) -> str:
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"} or parts.path or parts.query or parts.fragment:
        raise ValueError("Origin must contain only scheme, host, and explicit port")
    return urlunsplit((parts.scheme, _canonical_netloc(parts), "", "", ""))


def effective_origin(value: str) -> str | None:
    """Return an exact HTTP Origin with browser-default ports made explicit."""
    parts = urlsplit(value)
    if (
        parts.scheme not in {"http", "https"}
        or parts.hostname is None
        or parts.username is not None
        or parts.password is not None
    ):
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    if port is None:
        port = 80 if parts.scheme == "http" else 443
    hostname = parts.hostname.casefold()
    if ":" in hostname:
        hostname = f"[{hostname}]"
    return urlunsplit((parts.scheme, f"{hostname}:{port}", "", "", ""))


def canonical_base_url(value: str) -> str:
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"} or parts.query or parts.fragment:
        raise ValueError("base_url must be an HTTP URL without query or fragment")
    return urlunsplit(
        (parts.scheme, _canonical_netloc(parts), parts.path, "", "")
    )


def _normalized_config(value: Mapping[str, Any]) -> dict[str, Any]:
    normalized: dict[str, Any] = json.loads(json.dumps(value, ensure_ascii=False))
    environments = normalized["web"]["environments"]
    for environment in environments.values():
        environment["base_url"] = canonical_base_url(environment["base_url"])
        environment["allowed_origins"] = [
            canonical_origin(origin) for origin in environment["allowed_origins"]
        ]
    return QaAutoConfigV2.model_validate(normalized).model_dump(
        mode="json",
        exclude_none=True,
    )


def validate_config_data(
    context: RuntimeContext,
    value: object,
) -> dict[str, object]:
    issues = _input_issues(value)
    schema = _load_schema(context)
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    try:
        schema_errors = sorted(
            validator.iter_errors(value),
            key=lambda error: (_safe_path(tuple(error.absolute_path)), str(error.validator)),
        )
    except (RecursionError, TypeError, ValueError):
        schema_errors = []
        issues.append(
            ConfigIssue(
                code="VALIDATION_FAILED",
                path="/",
                message="configuration must be a finite JSON-compatible object",
            )
        )
    issues.extend(
        ConfigIssue(
            code=_schema_error_code(error),
            path=_safe_path(tuple(error.absolute_path)),
            message=_schema_error_message(error),
        )
        for error in schema_errors
    )

    normalized: dict[str, Any] | None = None
    if not issues and isinstance(value, Mapping):
        try:
            normalized = _normalized_config(value)
        except (KeyError, TypeError, ValueError):
            issues.append(
                ConfigIssue(
                    code="ORIGIN_DENIED",
                    path="/web/environments",
                    message="Web environment URLs must use exact canonical Origins",
                )
            )
        else:
            environments = normalized["web"]["environments"]
            for name, environment in environments.items():
                base_origin = canonical_origin(
                    urlunsplit((*urlsplit(environment["base_url"])[:2], "", "", ""))
                )
                if base_origin not in environment["allowed_origins"]:
                    issues.append(
                        ConfigIssue(
                            code="ORIGIN_DENIED",
                            path=f"/web/environments/{name}/base_url",
                            message="base_url Origin must be present in allowed_origins",
                        )
                    )
            aliases = normalized["secrets"]["browser_auth_aliases"]
            unknown_aliases = sorted(set(aliases) - set(environments))
            for name in unknown_aliases:
                issues.append(
                    ConfigIssue(
                        code="VALIDATION_FAILED",
                        path=f"/secrets/browser_auth_aliases/{name}",
                        message="browser credential alias references an unknown environment",
                    )
                )

    if issues:
        normalized = None
    unique = {
        (issue.code, issue.path, issue.message): issue
        for issue in issues
    }
    ordered = sorted(unique.values(), key=lambda issue: (issue.path, issue.code, issue.message))
    return {
        "valid": not ordered,
        "normalized": normalized,
        "issues": [issue.to_dict() for issue in ordered],
    }


def _read_yaml_mapping(path: Path) -> object:
    if path.is_symlink():
        raise ConfigV2Error(
            "VALIDATION_FAILED",
            "qa-auto.yaml cannot be a symbolic link",
            recovery="replace it with a workspace-owned regular file",
        )
    try:
        if path.stat().st_size > MAX_CONFIG_BYTES:
            raise ConfigV2Error(
                "VALIDATION_FAILED",
                "qa-auto.yaml exceeds the supported size limit",
                recovery="reduce the configuration to at most 1 MiB",
            )
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except ConfigV2Error:
        raise
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ConfigV2Error(
            "VALIDATION_FAILED",
            "qa-auto.yaml cannot be parsed safely",
            recovery="replace it with a valid UTF-8 YAML configuration",
        ) from exc


def get_config_result(context: RuntimeContext) -> dict[str, object]:
    path = context.workspace_root / "qa-auto.yaml"
    if not path.exists():
        raise ConfigV2Error(
            "CONFIG_NOT_FOUND",
            "qa-auto.yaml does not exist in the selected workspace",
            recovery="preview and confirm workspace initialization first",
        )
    value = _read_yaml_mapping(path)
    result = validate_config_data(context, value)
    version = value.get("version") if isinstance(value, Mapping) else None
    return {
        "version": version,
        "config": result["normalized"],
        "diagnostics": result["issues"],
    }


def load_config_model(context: RuntimeContext) -> QaAutoConfigV2:
    result = get_config_result(context)
    config = result["config"]
    if not isinstance(config, dict):
        raise ConfigV2Error(
            "VALIDATION_FAILED",
            "qa-auto.yaml does not satisfy the config v2 contract",
            recovery="run validate_config and resolve every reported issue",
        )
    return QaAutoConfigV2.model_validate(config)


def select_environment(
    context: RuntimeContext,
    environment_name: str,
) -> EnvironmentSelectionV2:
    config = load_config_model(context)
    environment = config.web.environments.get(environment_name)
    if environment is None:
        raise ConfigV2Error(
            "VALIDATION_FAILED",
            "the requested Web environment is not configured",
            recovery="select one of the configured environment names",
        )
    return EnvironmentSelectionV2(
        name=environment_name,
        base_url=environment.base_url,
        allowed_origins=environment.allowed_origins,
        auth_state_alias=environment.auth_state_alias,
        browser_auth_alias=config.secrets.browser_auth_aliases.get(environment_name),
        browser=config.web.browser,
        safety=config.web.safety,
    )


def pingcode_local_config(context: RuntimeContext) -> PingCodeLocalConfigV2:
    config = load_config_model(context)
    pingcode = config.pingcode
    return PingCodeLocalConfigV2(
        base_url=pingcode.base_url,
        project_id=pingcode.project_id,
        credential_alias=config.secrets.pingcode_credential_alias,
        requirement_work_item_type_id=pingcode.requirement_work_item_type_id,
        bug_work_item_type_id=pingcode.bug_work_item_type_id,
        field_mappings=pingcode.field_mappings,
        bug_defaults=pingcode.bug_defaults,
        live_testhub_sync=pingcode.live_testhub_sync,
        bug_status_publication=pingcode.bug_status_publication,
        attachment_upload=pingcode.attachment_upload,
    )


def read_yaml_config(path: Path) -> object:
    """Read a bounded YAML document for workspace inventory without exposing its values."""

    return _read_yaml_mapping(path)
