from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SENSITIVE_CONFIG_KEYS = {
    "access_token",
    "api_key",
    "authorization",
    "client_secret",
    "cookie",
    "credential",
    "id_token",
    "password",
    "private_key",
    "refresh_token",
    "session",
    "session_token",
    "token",
    "x_api_key",
}
ArtifactKind = Literal["junit", "screenshot", "trace", "video", "log"]
FrameworkKind = Literal["pytest", "playwright", "junit"]
ENVIRONMENT_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")
SELECTION_NAME = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")
FORBIDDEN_COMMAND_CHARS = {"\x00", "\n", "\r", ";", "|", "&", "`", ">", "<"}
SECRET_ARGUMENT_PATTERN = re.compile(
    r"(?i)(access[_-]?token|api[_-]?key|authorization|client[_-]?secret|cookie|credential|"
    r"id[_-]?token|password|private[_-]?key|refresh[_-]?token|session[_-]?token|x-api-key)"
)


def _argument_path(argument: str) -> Path:
    candidate = (
        argument.split("=", 1)[1] if argument.startswith("-") and "=" in argument else argument
    )
    return Path(candidate)


def _unsafe_argument_path(argument: str) -> bool:
    path = _argument_path(argument)
    return path.is_absolute() or ".." in path.parts


def default_artifacts() -> list[ArtifactKind]:
    return ["junit", "screenshot", "trace"]


class FrameworkConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: FrameworkKind
    command: str = Field(min_length=1)
    timeout_seconds: int = Field(default=900, ge=1, le=86_400)
    selections: dict[str, list[str]] = Field(default_factory=dict)
    environment_allowlist: list[str] = Field(default_factory=list)

    @field_validator("command")
    @classmethod
    def safe_command_template(cls, value: str) -> str:
        if "\n" in value or "\r" in value:
            raise ValueError("runner command must be a single line")
        if any(character in value for character in FORBIDDEN_COMMAND_CHARS):
            raise ValueError("runner command contains a forbidden shell control character")
        if SECRET_ARGUMENT_PATTERN.search(value):
            raise ValueError("runner command must not contain secret-like arguments")
        try:
            argv = shlex.split(value, posix=True)
        except ValueError as exc:
            raise ValueError("runner command is not valid controlled argv syntax") from exc
        if not argv:
            raise ValueError("runner command must contain an executable")
        for argument in argv:
            if _unsafe_argument_path(argument):
                raise ValueError("runner command paths must stay relative to the project root")
        return value

    @field_validator("selections")
    @classmethod
    def safe_selections(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        for name, arguments in value.items():
            if not SELECTION_NAME.fullmatch(name):
                raise ValueError("runner selection names must be stable identifiers")
            if not arguments:
                raise ValueError("runner selection argument lists must not be empty")
            for argument in arguments:
                if not argument or any(
                    character in argument for character in FORBIDDEN_COMMAND_CHARS
                ):
                    raise ValueError("runner selection contains an unsafe argument")
                if _unsafe_argument_path(argument):
                    raise ValueError("runner selection paths must stay inside the project root")
                if SECRET_ARGUMENT_PATTERN.search(argument):
                    raise ValueError("runner selections must not contain secret-like arguments")
        return value

    @field_validator("environment_allowlist")
    @classmethod
    def safe_environment_names(cls, value: list[str]) -> list[str]:
        normalized: list[str] = []
        for name in value:
            candidate = name.upper()
            if not ENVIRONMENT_NAME.fullmatch(candidate):
                raise ValueError("runner environment allowlist contains an invalid variable name")
            normalized_key = candidate.casefold().replace("-", "_")
            if normalized_key in SENSITIVE_CONFIG_KEYS or SECRET_ARGUMENT_PATTERN.search(candidate):
                raise ValueError("credential variables cannot be forwarded by the runner")
            if candidate not in normalized:
                normalized.append(candidate)
        return normalized


class ProjectConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)


class PingCodeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str | None = None
    test_library_id: str | None = None
    default_suite_id: str | None = None


class CaseAssetsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    directory: str = Field(default="qa-cases", min_length=1, max_length=256)

    @field_validator("directory")
    @classmethod
    def safe_relative_directory(cls, value: str) -> str:
        path = Path(value)
        if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
            raise ValueError("case asset directory must be a safe relative path")
        return path.as_posix()


class RegressionProfileConfig(BaseModel):
    """A declarative link between an exact runner selection and local case assets."""

    model_config = ConfigDict(extra="forbid")

    framework: FrameworkKind
    selection: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")
    local_case_ids: list[str] = Field(min_length=1)

    @field_validator("local_case_ids")
    @classmethod
    def stable_unique_case_ids(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("regression profile local_case_ids must be unique")
        if any(
            not re.fullmatch(r"[a-z0-9][a-z0-9._-]{7,127}", case_id)
            for case_id in value
        ):
            raise ValueError("regression profile contains an invalid local_case_id")
        return value


class RegressionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fixed_states: list[str] = Field(default_factory=lambda: ["待回归"])
    fixed_state_ids: list[str] = Field(default_factory=list)
    bug_type_ids: list[str] = Field(default_factory=list)
    smoke_tags: list[str] = Field(default_factory=lambda: ["smoke"])
    require_approval_for_high_risk: bool = True
    defect_dedup_window: str = Field(
        default="active",
        pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$",
    )
    profiles: dict[str, RegressionProfileConfig] = Field(default_factory=dict)

    @field_validator("fixed_states", "fixed_state_ids", "bug_type_ids", "smoke_tags")
    @classmethod
    def non_blank_policy_values(cls, value: list[str]) -> list[str]:
        if any(not item.strip() or any(char in item for char in "\r\n\x00") for item in value):
            raise ValueError("regression policy values must be non-blank single-line data")
        return value

    @field_validator("profiles")
    @classmethod
    def stable_profile_names(
        cls, value: dict[str, RegressionProfileConfig]
    ) -> dict[str, RegressionProfileConfig]:
        if any(SELECTION_NAME.fullmatch(name) is None for name in value):
            raise ValueError("regression profile names must be stable identifiers")
        return value


class ArtifactConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    include: list[ArtifactKind] = Field(default_factory=default_artifacts)
    retention_days: int = Field(default=30, ge=1, le=365)


class QaAutoConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    project: ProjectConfig
    frameworks: list[FrameworkConfig] = Field(min_length=1)
    pingcode: PingCodeConfig = Field(default_factory=PingCodeConfig)
    cases: CaseAssetsConfig = Field(default_factory=CaseAssetsConfig)
    regression: RegressionConfig = Field(default_factory=RegressionConfig)
    artifacts: ArtifactConfig = Field(default_factory=ArtifactConfig)

    @model_validator(mode="after")
    def regression_profiles_reference_runner_selections(self) -> QaAutoConfig:
        frameworks = {item.type: item for item in self.frameworks}
        for name, profile in self.regression.profiles.items():
            framework = frameworks.get(profile.framework)
            if framework is None:
                raise ValueError(
                    f"regression profile {name!r} references an unconfigured framework"
                )
            if profile.selection not in framework.selections:
                raise ValueError(
                    f"regression profile {name!r} references a missing runner selection"
                )
        return self


def _reject_sensitive_keys(value: Any, path: str = "$") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = str(key).casefold().replace("-", "_")
            if normalized in SENSITIVE_CONFIG_KEYS:
                raise ValueError(f"secret-like config key is forbidden at {path}.{key}")
            _reject_sensitive_keys(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _reject_sensitive_keys(item, f"{path}[{index}]")


def load_config(path: Path) -> QaAutoConfig:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("qa-auto.yaml must contain a mapping")
    _reject_sensitive_keys(raw)
    return QaAutoConfig.model_validate(raw)


def default_config(project_name: str) -> QaAutoConfig:
    return QaAutoConfig(
        project=ProjectConfig(name=project_name),
        frameworks=[
            FrameworkConfig(
                type="pytest",
                command="pytest -q --junitxml={junit_path}",
            ),
            FrameworkConfig(type="playwright", command="npx playwright test --reporter=junit"),
        ],
    )


def write_config(path: Path, config: QaAutoConfig) -> None:
    payload = config.model_dump(mode="json", exclude_none=True)
    path.write_text(
        yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
