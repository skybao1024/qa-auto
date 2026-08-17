from __future__ import annotations

import json
import os
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname

import yaml

from qa_auto.auth.connection import ConnectionManager
from qa_auto.auth.keychain import KeyringCredentialStore
from qa_auto.storage.database import Database

DEFAULT_CONNECTION_ID = "default"
PLUGIN_ROOT_ENV = "QA_AUTO_PLUGIN_ROOT"
WORKSPACE_ROOT_ENV = "QA_AUTO_WORKSPACE_ROOT"
LEGACY_WORKSPACE_ROOT_ENV = "QA_AUTO_PROJECT_ROOT"
STATE_ROOT_ENV = "QA_AUTO_STATE_ROOT"
LEGACY_STATE_ROOT_ENV = "QA_AUTO_STATE_DIR"
STATE_DIRECTORY_NAME = ".qa-auto"
MCP_CONTRACT_VERSION = 2


def _distribution_plugin_root() -> Path | None:
    """Return the local source recorded by the prepared QA Auto tool runtime."""
    try:
        direct_url = metadata.distribution("qa-auto").read_text("direct_url.json")
        payload = json.loads(direct_url) if direct_url is not None else None
    except (metadata.PackageNotFoundError, json.JSONDecodeError, OSError):
        return None
    if not isinstance(payload, dict):
        return None
    raw_url = payload.get("url")
    if not isinstance(raw_url, str):
        return None
    parsed = urlparse(raw_url)
    if parsed.scheme != "file" or parsed.netloc not in ("", "localhost"):
        return None
    return Path(url2pathname(unquote(parsed.path)))


@dataclass(frozen=True)
class RuntimeDiagnostic:
    code: str
    message: str
    recoverable: bool
    severity: str = "error"

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "message": self.message,
            "recoverable": self.recoverable,
            "severity": self.severity,
        }


class RuntimeRootError(ValueError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        recovery: str,
    ) -> None:
        super().__init__(f"{code}: {message} Recovery: {recovery}")
        self.code = code
        self.message = message
        self.recovery = recovery

    def diagnostic(self) -> RuntimeDiagnostic:
        return RuntimeDiagnostic(
            code=self.code,
            message=f"{self.message} Recovery: {self.recovery}",
            recoverable=True,
        )


@dataclass(frozen=True)
class RuntimeContext:
    plugin_root: Path
    workspace_root: Path
    state_root: Path
    diagnostics: tuple[RuntimeDiagnostic, ...] = ()

    def roots_dict(self) -> dict[str, str]:
        return {
            "plugin_root": str(self.plugin_root),
            "workspace_root": str(self.workspace_root),
            "state_root": str(self.state_root),
        }


def _path_candidate(value: str | Path, *, base: Path, kind: str) -> Path:
    if isinstance(value, str) and not value.strip():
        raise RuntimeRootError(
            "VALIDATION_FAILED",
            f"{kind} must not be empty",
            recovery=f"provide an existing {kind} directory",
        )
    raw = Path(value).expanduser()
    if ".." in raw.parts:
        raise RuntimeRootError(
            "VALIDATION_FAILED",
            f"{kind} must not contain '..' traversal segments",
            recovery=f"provide a normalized {kind} path",
        )
    return raw if raw.is_absolute() else base / raw


def _existing_directory(value: str | Path, *, base: Path, kind: str) -> Path:
    candidate = _path_candidate(value, base=base, kind=kind)
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise RuntimeRootError(
            "WORKSPACE_NOT_FOUND" if kind == "workspace_root" else "PLUGIN_ROOT_INVALID",
            f"{kind} does not resolve to an existing directory",
            recovery=f"create or select a valid {kind} directory",
        ) from exc
    if not resolved.is_dir():
        raise RuntimeRootError(
            "WORKSPACE_NOT_FOUND" if kind == "workspace_root" else "PLUGIN_ROOT_INVALID",
            f"{kind} is not a directory",
            recovery=f"select a directory for {kind}",
        )
    return resolved


def _plugin_root(
    explicit: str | Path | None,
    *,
    environment: Mapping[str, str],
    cwd: Path,
) -> Path:
    def resolved_environment_value(name: str) -> str | None:
        value = environment.get(name)
        if value is None or not value.strip() or "${" in value:
            return None
        return value

    selected: str | Path
    if explicit is not None:
        selected = explicit
    elif configured := resolved_environment_value(PLUGIN_ROOT_ENV):
        selected = configured
    elif configured := resolved_environment_value("PLUGIN_ROOT"):
        selected = configured
    elif installed_root := _distribution_plugin_root():
        selected = installed_root
    else:
        selected = Path(__file__).resolve().parents[2]
    root = _existing_directory(selected, base=cwd, kind="plugin_root")
    required_files = (
        root / ".codex-plugin" / "plugin.json",
        root / ".mcp.json",
        root / "pyproject.toml",
    )
    runtime_package = root / "src" / "qa_auto"
    required_paths = (*required_files, runtime_package)
    try:
        paths_are_contained = all(
            path.resolve(strict=True).is_relative_to(root) for path in required_paths
        )
    except (OSError, RuntimeError):
        paths_are_contained = False
    if (
        not all(path.is_file() for path in required_files)
        or not runtime_package.is_dir()
        or not paths_are_contained
    ):
        raise RuntimeRootError(
            "PLUGIN_ROOT_INVALID",
            "plugin_root is missing packaged QA Auto runtime metadata",
            recovery="reinstall or restore a verified QA Auto plugin package",
        )
    return root


def _workspace_selection(
    explicit: str | Path | None,
    *,
    environment: Mapping[str, str],
    cwd: Path,
) -> tuple[str | Path, tuple[RuntimeDiagnostic, ...]]:
    if explicit is not None:
        return explicit, ()
    if configured := environment.get(WORKSPACE_ROOT_ENV):
        return configured, ()
    if configured := environment.get(LEGACY_WORKSPACE_ROOT_ENV):
        return configured, (
            RuntimeDiagnostic(
                code="LEGACY_WORKSPACE_ROOT_ENV",
                message=(
                    f"{LEGACY_WORKSPACE_ROOT_ENV} is a v1 compatibility alias; "
                    f"use {WORKSPACE_ROOT_ENV} or a structured workspace_root input"
                ),
                recoverable=True,
                severity="warning",
            ),
        )
    return cwd, (
        RuntimeDiagnostic(
            code="WORKSPACE_ROOT_FROM_CWD",
            message="workspace_root was inherited from the MCP process working directory",
            recoverable=True,
            severity="info",
        ),
    )


def _state_root(
    workspace: Path,
    *,
    environment: Mapping[str, str],
    cwd: Path,
) -> tuple[Path, tuple[RuntimeDiagnostic, ...]]:
    expected = workspace / STATE_DIRECTORY_NAME
    diagnostics: list[RuntimeDiagnostic] = []
    for variable in (STATE_ROOT_ENV, LEGACY_STATE_ROOT_ENV):
        configured = environment.get(variable)
        if configured is None:
            continue
        candidate = _path_candidate(configured, base=cwd, kind="state_root").resolve(
            strict=False
        )
        if candidate != expected:
            raise RuntimeRootError(
                "STATE_ROOT_FORBIDDEN",
                f"{variable} cannot move state outside <workspace>/{STATE_DIRECTORY_NAME}",
                recovery=f"remove {variable}; state_root is derived from workspace_root",
            )
        diagnostics.append(
            RuntimeDiagnostic(
                code=(
                    "LEGACY_STATE_ROOT_ENV"
                    if variable == LEGACY_STATE_ROOT_ENV
                    else "FIXED_STATE_ROOT"
                ),
                message=(
                    f"{variable} is redundant; state_root is always "
                    f"<workspace>/{STATE_DIRECTORY_NAME}"
                ),
                recoverable=True,
                severity="warning",
            )
        )
    if expected.exists():
        if expected.is_symlink():
            raise RuntimeRootError(
                "STATE_ROOT_INVALID",
                "state_root cannot be a symbolic link",
                recovery=f"replace {STATE_DIRECTORY_NAME} with a workspace-owned directory",
            )
        try:
            resolved = expected.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise RuntimeRootError(
                "STATE_ROOT_INVALID",
                "state_root cannot be resolved safely",
                recovery=f"replace {STATE_DIRECTORY_NAME} with a workspace-owned directory",
            ) from exc
        if not resolved.is_dir() or not resolved.is_relative_to(workspace):
            raise RuntimeRootError(
                "STATE_ROOT_INVALID",
                "state_root must be a directory contained by workspace_root",
                recovery=f"replace {STATE_DIRECTORY_NAME} with a workspace-owned directory",
            )
        expected = resolved
    return expected, tuple(diagnostics)


def resolve_runtime_context(
    workspace_root: str | Path | None = None,
    *,
    plugin_root: str | Path | None = None,
    environment: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> RuntimeContext:
    env = os.environ if environment is None else environment
    process_cwd = (cwd or Path.cwd()).resolve(strict=True)
    plugin = _plugin_root(plugin_root, environment=env, cwd=process_cwd)
    selected_workspace, workspace_diagnostics = _workspace_selection(
        workspace_root,
        environment=env,
        cwd=process_cwd,
    )
    workspace = _existing_directory(
        selected_workspace,
        base=process_cwd,
        kind="workspace_root",
    )
    if workspace == plugin or workspace.is_relative_to(plugin):
        raise RuntimeRootError(
            "WORKSPACE_IS_PLUGIN_ROOT",
            "workspace_root cannot be the plugin_root or a directory inside it",
            recovery="select the separate user test workspace opened by the Codex session",
        )
    state, state_diagnostics = _state_root(workspace, environment=env, cwd=process_cwd)
    return RuntimeContext(
        plugin_root=plugin,
        workspace_root=workspace,
        state_root=state,
        diagnostics=workspace_diagnostics + state_diagnostics,
    )


def plugin_root() -> Path:
    return _plugin_root(None, environment=os.environ, cwd=Path.cwd().resolve(strict=True))


def workspace_root(root: str | Path | None = None) -> Path:
    return resolve_runtime_context(root).workspace_root


def project_root() -> Path:
    """Return the workspace root for v1 callers during the explicit v2 transition."""

    return workspace_root()


def state_dir(root: Path | None = None) -> Path:
    return resolve_runtime_context(root).state_root


def connection_manager(
    root: Path | None = None,
    *,
    read_only: bool = False,
) -> ConnectionManager:
    return ConnectionManager(
        state_database(root, read_only=read_only),
        KeyringCredentialStore(),
    )


def state_database(
    root: Path | None = None,
    *,
    read_only: bool = False,
) -> Database:
    database = Database(state_dir(root) / "state.db", read_only=read_only)
    if not read_only:
        database.initialize()
    return database


def _read_plugin_versions(
    context: RuntimeContext,
) -> tuple[dict[str, object], list[RuntimeDiagnostic]]:
    diagnostics: list[RuntimeDiagnostic] = []
    versions: dict[str, object] = {
        "plugin": None,
        "python_package": None,
        "mcp_contract": MCP_CONTRACT_VERSION,
    }
    try:
        manifest = json.loads(
            (context.plugin_root / ".codex-plugin" / "plugin.json").read_text(
                encoding="utf-8"
            )
        )
        project = tomllib.loads(
            (context.plugin_root / "pyproject.toml").read_text(encoding="utf-8")
        )
        manifest_version = manifest.get("version") if isinstance(manifest, dict) else None
        project_data = project.get("project")
        package_version = project_data.get("version") if isinstance(project_data, dict) else None
        versions["plugin"] = manifest_version
        versions["python_package"] = package_version
        manifest_base = (
            manifest_version.split("+", 1)[0] if isinstance(manifest_version, str) else None
        )
        if not isinstance(package_version, str) or manifest_base != package_version:
            diagnostics.append(
                RuntimeDiagnostic(
                    code="RUNTIME_VERSION_MISMATCH",
                    message="plugin manifest and Python package base versions do not match",
                    recoverable=True,
                )
            )
    except (OSError, ValueError, json.JSONDecodeError, tomllib.TOMLDecodeError):
        diagnostics.append(
            RuntimeDiagnostic(
                code="RUNTIME_METADATA_INVALID",
                message="packaged runtime metadata cannot be parsed",
                recoverable=True,
            )
        )
    return versions, diagnostics


def _browser_runtime_ready() -> bool:
    from qa_auto.web.playwright_executor import browser_runtime_ready

    return browser_runtime_ready()


def inspect_workspace(
    context: RuntimeContext,
    *,
    browser_probe: Callable[[], bool] | None = None,
) -> dict[str, object]:
    versions, diagnostics = _read_plugin_versions(context)
    diagnostics = [*context.diagnostics, *diagnostics]
    config_path = context.workspace_root / "qa-auto.yaml"
    public_root = context.workspace_root / "qa-tests"
    config_version: object = None
    config_valid = True
    if config_path.exists():
        try:
            payload: Any = yaml.safe_load(config_path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or not isinstance(payload.get("version"), int):
                raise ValueError("configuration version is missing")
            config_version = payload["version"]
        except (OSError, ValueError, yaml.YAMLError):
            config_valid = False
            diagnostics.append(
                RuntimeDiagnostic(
                    code="VALIDATION_FAILED",
                    message="qa-auto.yaml is not a parseable versioned configuration",
                    recoverable=True,
                )
            )
    versions["config"] = config_version

    if not config_valid:
        state = "invalid"
    elif config_version == 2:
        state = "v2"
    elif config_version == 1 and public_root.exists():
        state = "conflict"
        diagnostics.append(
            RuntimeDiagnostic(
                code="VERSION_CONFLICT",
                message="v1 qa-auto.yaml and v2 qa-tests assets coexist; no migration was applied",
                recoverable=True,
            )
        )
    elif config_version == 1:
        state = "legacy_v1"
        diagnostics.append(
            RuntimeDiagnostic(
                code="VERSION_UNSUPPORTED",
                message="qa-auto.yaml version 1 requires an explicit future migration workflow",
                recoverable=True,
            )
        )
    elif config_version is not None:
        state = "unsupported"
        diagnostics.append(
            RuntimeDiagnostic(
                code="VERSION_UNSUPPORTED",
                message=f"qa-auto.yaml version {config_version!r} is not supported by v2",
                recoverable=True,
            )
        )
    elif public_root.exists() or context.state_root.exists():
        state = "uninitialized"
    else:
        state = "empty"

    runtime_error_codes = {"RUNTIME_VERSION_MISMATCH", "RUNTIME_METADATA_INVALID"}
    if any(item.code in runtime_error_codes for item in diagnostics):
        state = "invalid"
    probe = browser_probe or _browser_runtime_ready
    browser_ready = probe()
    return {
        "workspace_root": str(context.workspace_root),
        "state": state,
        "detected_versions": versions,
        "diagnostics": [item.to_dict() for item in diagnostics],
        "roots": context.roots_dict(),
        "browser_runtime": {
            "status": "ready" if browser_ready else "missing",
            "engine": "chromium",
            "browser_starts": 0,
        },
        "writes_performed": 0,
        "pingcode_network_requests": 0,
        "pingcode_writes": 0,
    }


def inspect_workspace_root(
    requested_workspace_root: str | Path,
    *,
    plugin_root: str | Path | None = None,
    environment: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> dict[str, object]:
    try:
        context = resolve_runtime_context(
            requested_workspace_root,
            plugin_root=plugin_root,
            environment=environment,
            cwd=cwd,
        )
    except RuntimeRootError as exc:
        return {
            "workspace_root": str(requested_workspace_root),
            "state": "invalid",
            "detected_versions": {},
            "diagnostics": [exc.diagnostic().to_dict()],
            "writes_performed": 0,
            "pingcode_network_requests": 0,
            "pingcode_writes": 0,
        }
    return inspect_workspace(context)
