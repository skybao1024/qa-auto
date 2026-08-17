from __future__ import annotations

import asyncio
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Annotated, Any, cast
from urllib.parse import urlsplit, urlunsplit

import typer
import yaml
from pydantic import SecretStr, ValidationError

from qa_auto.auth.client_credentials import PingCodeClientCredentialsIssuer, TokenIssueError
from qa_auto.auth.keychain import CredentialStore, KeyringCredentialStore
from qa_auto.auth.tokens import ClientCredentials
from qa_auto.config import FrameworkKind, default_config, load_config, write_config
from qa_auto.config_v2 import (
    ConfigV2Error,
    canonical_base_url,
    canonical_origin,
    get_config_result,
    load_config_model,
    pingcode_local_config,
    validate_config_data,
)
from qa_auto.defects.service import DefectDraftService
from qa_auto.packaging import (
    build_plugin_archive,
    inspect_plugin,
    stage_plugin,
    verify_plugin_archive,
    verify_staged_plugin,
)
from qa_auto.plugin_install import (
    DEFAULT_MARKETPLACE_FILE,
    LocalPluginInstallError,
    apply_local_plugin_install,
    discover_codex_plugin_skills,
    preview_local_plugin_install,
    smoke_plugin_mcp,
)
from qa_auto.regression.service import RegressionService
from qa_auto.runtime import (
    DEFAULT_CONNECTION_ID,
    RuntimeRootError,
    connection_manager,
    resolve_runtime_context,
    state_database,
)
from qa_auto.services.automation import AutomationService
from qa_auto.services.config_updates import (
    ConfigUpdateError,
    apply_config_update,
    preview_config_update,
)
from qa_auto.services.credential_aliases import (
    CredentialAliasService,
    CredentialAliasServiceError,
)
from qa_auto.services.pingcode_connection import (
    PingCodeConnectionResult,
    PingCodeConnectionState,
    PingCodeProjectResolution,
    PingCodeProjectResolver,
)
from qa_auto.services.setup_context import inspect_pingcode_prerequisites
from qa_auto.services.workspace_setup import (
    WorkspaceSetupError,
    apply_workspace_init,
    preview_workspace_init,
)

app = typer.Typer(no_args_is_help=True, help="QA Auto local setup and diagnostics.")
DEFAULT_PROJECT_PATH = Path.cwd()
ProjectPathOption = Annotated[Path, typer.Option("--project-path", file_okay=False)]
WorkspaceRootOption = Annotated[Path, typer.Option("--workspace-root", file_okay=False)]
CandidateConfigOption = Annotated[
    Path,
    typer.Option(
        "--candidate-config",
        dir_okay=False,
        help="Workspace-owned YAML candidate to validate and bind to the exact scope.",
    ),
]
PluginRootOption = Annotated[
    Path | None,
    typer.Option(
        "--plugin-root",
        file_okay=False,
        help="Optional QA Auto plugin root override for local diagnostics.",
    ),
]

LocalSetupError = (
    ConfigUpdateError
    | ConfigV2Error
    | CredentialAliasServiceError
    | RuntimeRootError
    | WorkspaceSetupError
)


@app.command("browser-runtime-install", hidden=True)
def browser_runtime_install() -> None:
    """Install the Playwright-pinned Chromium runtime inside the managed tool environment."""
    environment = os.environ.copy()
    environment["PLAYWRIGHT_BROWSERS_PATH"] = "0"
    try:
        completed = subprocess.run(
            [sys.executable, "-m", "playwright", "install", "chromium"],
            check=False,
            capture_output=True,
            text=True,
            timeout=900,
            env=environment,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        _json_output(
            {
                "ok": False,
                "code": "BROWSER_RUNTIME_INSTALL_FAILED",
                "message": f"Chromium runtime preparation did not complete: {type(exc).__name__}",
            },
            error=True,
        )
        raise typer.Exit(code=1) from None
    if completed.returncode != 0:
        _json_output(
            {
                "ok": False,
                "code": "BROWSER_RUNTIME_INSTALL_FAILED",
                "message": (
                    f"Chromium runtime preparation exited with status {completed.returncode}"
                ),
            },
            error=True,
        )
        raise typer.Exit(code=1)
    _json_output(
        {
            "ok": True,
            "browser": "chromium",
            "playwright_browsers_path": "managed-runtime",
        }
    )


def _json_output(payload: object, *, error: bool = False) -> None:
    typer.echo(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
        err=error,
    )


def _local_setup_failure(exc: LocalSetupError) -> None:
    error: dict[str, object] = {
        "code": exc.code,
        "message": exc.message,
        "recovery": exc.recovery,
    }
    if isinstance(exc, ConfigUpdateError) and exc.issues:
        error["issues"] = list(exc.issues)
    _json_output(
        {
            "error": error,
            "pingcode_network_requests": 0,
            "pingcode_writes": 0,
            "secret_values_returned": 0,
        },
        error=True,
    )
    raise typer.Exit(code=2)


def _configured_credential_alias(workspace_root: Path, plugin_root: Path | None) -> str:
    context = resolve_runtime_context(workspace_root, plugin_root=plugin_root)
    config = pingcode_local_config(context)
    if (
        config.project_id == "configure-project-id"
        or config.credential_alias == "configure-credential-alias"
    ):
        raise ConfigV2Error(
            "VALIDATION_FAILED",
            "PingCode project ID and credential alias still contain setup placeholders",
            recovery="edit qa-auto.yaml with non-secret project and alias values, then validate it",
        )
    return config.credential_alias


def _prompt_client_credentials() -> ClientCredentials:
    client_id = typer.prompt("PingCode client_id", hide_input=True, err=True)
    client_secret = SecretStr(
        typer.prompt(
            "PingCode client_secret",
            hide_input=True,
            confirmation_prompt=True,
            err=True,
        )
    )
    try:
        return ClientCredentials(client_id=client_id, client_secret=client_secret)
    except ValidationError as exc:
        raise ConfigV2Error(
            "VALIDATION_FAILED",
            "PingCode Client Credentials did not satisfy local validation",
            recovery="retry with non-empty Client Credentials values",
        ) from exc


def _default_credential_alias(workspace_root: Path) -> str:
    normalized = re.sub(r"[^A-Za-z0-9._-]+", "-", workspace_root.name).strip("._-")
    prefix = normalized[:118].rstrip("._-") or "qa-auto-project"
    return f"{prefix}-pingcode"


def _prompt_business_value(
    label: str,
    supplied: str | None,
    *,
    default: str | None = None,
) -> str:
    if supplied is not None:
        return supplied.strip()
    if default is None:
        return cast(str, typer.prompt(label)).strip()
    return cast(str, typer.prompt(label, default=default)).strip()


def _canonical_test_target(value: str) -> tuple[str, str]:
    parts = urlsplit(value.strip())
    if (
        parts.scheme not in {"http", "https"}
        or parts.hostname is None
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise ConfigV2Error(
            "ORIGIN_DENIED",
            "the test URL must be an HTTP(S) address without credentials, query, or fragment",
            recovery="enter the exact base address of the Web environment",
        )
    try:
        port = parts.port
    except ValueError as exc:
        raise ConfigV2Error(
            "ORIGIN_DENIED",
            "the test URL contains an invalid port",
            recovery="enter a valid HTTP(S) test address",
        ) from exc
    resolved_port = port if port is not None else (443 if parts.scheme == "https" else 80)
    hostname = parts.hostname.casefold()
    if ":" in hostname:
        hostname = f"[{hostname}]"
    explicit = urlunsplit((parts.scheme, f"{hostname}:{resolved_port}", parts.path, "", ""))
    base_url = canonical_base_url(explicit)
    origin = canonical_origin(urlunsplit((parts.scheme, f"{hostname}:{resolved_port}", "", "", "")))
    return base_url, origin


def _safe_pingcode_api_url(value: str) -> str:
    parts = urlsplit(value.strip())
    if (
        parts.scheme != "https"
        or parts.hostname is None
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise ConfigV2Error(
            "VALIDATION_FAILED",
            "the PingCode API address must be a credential-free HTTPS URL",
            recovery="enter the approved PingCode HTTPS API base address",
        )
    return value.strip().rstrip("/")


def _project_selector(
    supplied: str | None,
    current_project_id: str,
) -> tuple[str, str]:
    if supplied is not None:
        value = supplied.strip()
        if not value:
            raise ConfigV2Error(
                "VALIDATION_FAILED",
                "the PingCode project code or name cannot be empty",
                recovery="enter the project code shown in PingCode, such as PUL",
            )
        return value, value
    if current_project_id == "configure-project-id":
        value = cast(str, typer.prompt("PingCode 项目代号或名称")).strip()
        return value, value
    value = cast(
        str,
        typer.prompt(
            "PingCode 项目代号或名称 (直接回车保留当前项目)",
            default="",
            show_default=False,
        ),
    ).strip()
    if value:
        return value, value
    return current_project_id, "保留当前项目"


def _business_config_request(
    workspace_root: Path,
    plugin_root: Path | None,
    *,
    environment_name: str,
    test_url: str | None,
    pingcode_api_url: str | None,
    pingcode_project_id: str | None,
    credential_alias: str | None,
) -> tuple[dict[str, Any], dict[str, str]]:
    context = resolve_runtime_context(workspace_root, plugin_root=plugin_root)
    candidate = load_config_model(context).model_dump(mode="json", exclude_none=True)
    environments = cast(dict[str, dict[str, Any]], candidate["web"]["environments"])
    current_environment = environments.get(environment_name)
    if current_environment is None:
        raise ConfigV2Error(
            "VALIDATION_FAILED",
            "the selected Web environment is not configured",
            recovery="select an existing Web environment name",
        )
    pingcode = cast(dict[str, Any], candidate["pingcode"])
    secrets = cast(dict[str, Any], candidate["secrets"])
    current_project_id = cast(str, pingcode["project_id"])
    current_alias = cast(str, secrets["pingcode_credential_alias"])

    resolved_test_url = _prompt_business_value(
        "Web 测试地址",
        test_url,
        default=cast(str, current_environment["base_url"]),
    )
    base_url, origin = _canonical_test_target(resolved_test_url)
    resolved_api_url = _safe_pingcode_api_url(
        pingcode_api_url if pingcode_api_url is not None else cast(str, pingcode["base_url"])
    )
    resolved_project_selector, project_display = _project_selector(
        pingcode_project_id,
        current_project_id,
    )
    if credential_alias is None:
        resolved_alias = (
            _default_credential_alias(workspace_root)
            if current_alias == "configure-credential-alias"
            else current_alias
        )
    else:
        resolved_alias = credential_alias.strip()

    current_environment["base_url"] = base_url
    current_environment["allowed_origins"] = [origin]
    pingcode["base_url"] = resolved_api_url
    secrets["pingcode_credential_alias"] = resolved_alias

    return candidate, {
        "test_url": base_url,
        "pingcode_api_url": cast(str, pingcode["base_url"]),
        "pingcode_project_selector": resolved_project_selector,
        "pingcode_project_display": project_display,
        "credential_alias": resolved_alias,
    }


def _validated_business_config(
    workspace_root: Path,
    plugin_root: Path | None,
    candidate: dict[str, Any],
    *,
    project_id: str,
) -> dict[str, Any]:
    context = resolve_runtime_context(workspace_root, plugin_root=plugin_root)
    pingcode = cast(dict[str, Any], candidate["pingcode"])
    pingcode["project_id"] = project_id

    validation = validate_config_data(context, candidate)
    normalized = validation["normalized"]
    if validation["valid"] is not True or not isinstance(normalized, dict):
        raw_issues = validation["issues"]
        issues = (
            tuple(cast(dict[str, object], issue) for issue in raw_issues if isinstance(issue, dict))
            if isinstance(raw_issues, list)
            else ()
        )
        raise ConfigUpdateError(
            "VALIDATION_FAILED",
            "the requested environment settings do not satisfy the QA Auto v2 contract",
            recovery="correct the reported business values and rerun qa-auto configure",
            issues=issues,
        )
    return normalized


def _stage_business_config(workspace_root: Path, config: dict[str, Any]) -> Path:
    try:
        descriptor, name = tempfile.mkstemp(
            prefix=".qa-auto-configure-",
            suffix=".yaml",
            dir=workspace_root,
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            yaml.safe_dump(config, stream, allow_unicode=True, sort_keys=False)
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as exc:
        raise ConfigUpdateError(
            "LOCAL_WRITE_FAILED",
            "the environment configuration could not be staged safely",
            recovery="inspect workspace permissions and retry qa-auto configure",
        ) from exc
    return Path(name)


def _apply_business_config(
    workspace_root: Path,
    plugin_root: Path | None,
    candidate: dict[str, Any],
) -> None:
    candidate_path = _stage_business_config(workspace_root, candidate)
    try:
        preview = preview_config_update(
            workspace_root,
            candidate_path,
            plugin_root=plugin_root,
        )
        apply_config_update(
            workspace_root,
            candidate_path,
            preview_id=cast(str, preview["preview_id"]),
            scope_digest=cast(str, preview["scope_digest"]),
            confirmed=True,
            plugin_root=plugin_root,
        )
    finally:
        candidate_path.unlink(missing_ok=True)


async def _resolve_pingcode_project(
    base_url: str,
    credential_alias: str,
    project_selector: str,
    credential_store: CredentialStore,
) -> PingCodeProjectResolution:
    return await PingCodeProjectResolver(
        base_url,
        credential_alias,
        credential_store,
    ).resolve(project_selector)


def _connection_failure_message(result: PingCodeConnectionResult) -> str:
    messages = {
        PingCodeConnectionState.AUTH_REQUIRED: "PingCode 凭据无效或尚未就绪",
        PingCodeConnectionState.PERMISSION_DENIED: "PingCode 应用无权读取目标项目",
        PingCodeConnectionState.RESOURCE_NOT_FOUND: (
            "项目代号或名称不匹配, 或 PingCode 应用看不到该项目"
        ),
        PingCodeConnectionState.REMOTE_ERROR: "PingCode 服务暂时无法完成只读检查",
    }
    return messages.get(result.state, "PingCode 只读连接检查未通过")


def _business_setup_failure(exc: LocalSetupError) -> None:
    messages = {
        "WORKSPACE_CONFLICT": "当前项目与 QA Auto v2 环境存在冲突",
        "ORIGIN_DENIED": "测试地址不符合安全要求",
        "KEYCHAIN_UNAVAILABLE": "本机钥匙串不可用",
        "KEYCHAIN_OPERATION_FAILED": "本机钥匙串操作失败",
        "CREDENTIAL_ENTRY_INVALID": "本机 PingCode 凭据记录无效",
        "VALIDATION_FAILED": "环境配置值无效",
    }
    typer.echo(f"环境配置未完成: {messages.get(exc.code, exc.message)}", err=True)
    typer.echo(f"处理建议: {exc.recovery}", err=True)
    raise typer.Exit(code=2)


@app.command("init")
def initialize(
    project_path: ProjectPathOption = DEFAULT_PROJECT_PATH,
    force: Annotated[
        bool, typer.Option("--force", help="Replace an existing non-secret config.")
    ] = False,
) -> None:
    root = project_path.expanduser().resolve()
    config_path = root / "qa-auto.yaml"
    if config_path.exists() and not force:
        raise typer.BadParameter(f"Config already exists: {config_path}")
    root.mkdir(parents=True, exist_ok=True)
    write_config(config_path, default_config(root.name))
    state_path = root / ".qa-auto"
    state_path.mkdir(parents=True, exist_ok=True)
    connection_manager(root)
    typer.echo(f"Initialized QA Auto: {config_path}")


@app.command("doctor")
def doctor(
    project_path: ProjectPathOption = DEFAULT_PROJECT_PATH,
) -> None:
    root = project_path.expanduser().resolve()
    checks: dict[str, object] = {
        "python": {
            "ok": sys.version_info >= (3, 12),
            "version": platform.python_version(),
        },
        "project_root": str(root),
        "config": {"ok": False},
        "state_directory": {"ok": False},
        "os_keychain": {"ok": KeyringCredentialStore().available()},
    }
    config_path = root / "qa-auto.yaml"
    try:
        load_config(config_path)
        checks["config"] = {"ok": True, "path": str(config_path)}
    except (OSError, ValueError, ValidationError) as exc:
        checks["config"] = {"ok": False, "error_type": type(exc).__name__}
    state_path = root / ".qa-auto"
    checks["state_directory"] = {
        "ok": state_path.is_dir() and not state_path.is_symlink(),
        "path": str(state_path),
    }
    checks["pingcode_connection"] = (
        connection_manager(root, read_only=True)
        .status(DEFAULT_CONNECTION_ID)
        .model_dump(mode="json")
    )
    typer.echo(json.dumps(checks, ensure_ascii=False, indent=2, sort_keys=True))


@app.command("setup")
def setup(
    workspace_root: WorkspaceRootOption = DEFAULT_PROJECT_PATH,
    plugin_root: PluginRootOption = None,
) -> None:
    """Preview v2 workspace setup and inspect only local, non-secret prerequisites."""
    root = workspace_root.expanduser().resolve()
    plugin = plugin_root.expanduser().resolve() if plugin_root is not None else None
    try:
        context = resolve_runtime_context(root, plugin_root=plugin)
        preview = preview_workspace_init(root, plugin_root=plugin)
        config_result: dict[str, object] | None = None
        prerequisites: dict[str, object] | None = None
        config_path = context.workspace_root / "qa-auto.yaml"
        if config_path.exists() or config_path.is_symlink():
            config_result = get_config_result(context)
            if isinstance(config_result["config"], dict):
                prerequisites = inspect_pingcode_prerequisites(
                    context,
                    CredentialAliasService(KeyringCredentialStore()),
                ).model_dump(mode="json")

        if preview["conflicts"]:
            state = "workspace_conflict"
        elif config_result is not None and config_result["config"] is None:
            state = "config_invalid"
        elif preview["creates"]:
            state = "initialization_required"
        else:
            state = "configured"
        _json_output(
            {
                "schema": "qa-auto.setup/v2",
                "state": state,
                "roots": context.roots_dict(),
                "workspace_init": preview,
                "config": config_result,
                "pingcode_prerequisites": prerequisites,
                "pingcode_network_requests": 0,
                "pingcode_writes": 0,
                "secret_values_returned": 0,
            }
        )
    except (
        ConfigV2Error,
        CredentialAliasServiceError,
        RuntimeRootError,
        WorkspaceSetupError,
    ) as exc:
        _local_setup_failure(exc)


@app.command("configure")
def configure(
    test_url: Annotated[
        str | None,
        typer.Option("--test-url", help="Web test base address."),
    ] = None,
    pingcode_api_url: Annotated[
        str | None,
        typer.Option("--pingcode-api-url", help="PingCode HTTPS API base address."),
    ] = None,
    pingcode_project_id: Annotated[
        str | None,
        typer.Option(
            "--pingcode-project",
            "--pingcode-project-id",
            help="PingCode project code, unique name, or internal ID.",
        ),
    ] = None,
    credential_alias: Annotated[
        str | None,
        typer.Option("--credential-alias", help="Non-secret local Keychain alias."),
    ] = None,
    environment_name: Annotated[
        str,
        typer.Option("--environment", help="Existing Web environment to configure."),
    ] = "local",
    confirm: Annotated[
        bool,
        typer.Option("--confirm", help="Apply the displayed business settings."),
    ] = False,
    skip_credentials: Annotated[
        bool,
        typer.Option(
            "--skip-credentials",
            help="Configure only non-secret values without prompting for Keychain credentials.",
        ),
    ] = False,
    replace_credentials: Annotated[
        bool,
        typer.Option(
            "--replace-credentials",
            help="Replace credentials in the configured alias through hidden prompts.",
        ),
    ] = False,
    skip_connection_check: Annotated[
        bool,
        typer.Option(
            "--skip-connection-check",
            help="Do not perform the final read-only PingCode connection check.",
        ),
    ] = False,
    workspace_root: WorkspaceRootOption = DEFAULT_PROJECT_PATH,
    plugin_root: PluginRootOption = None,
) -> None:
    """Configure the test target and PingCode through one tester-facing flow."""
    if skip_credentials and replace_credentials:
        raise typer.BadParameter(
            "--skip-credentials and --replace-credentials cannot be used together"
        )
    root = workspace_root.expanduser().resolve()
    plugin = plugin_root.expanduser().resolve() if plugin_root is not None else None
    try:
        workspace_preview = preview_workspace_init(root, plugin_root=plugin)
        if workspace_preview["conflicts"]:
            raise WorkspaceSetupError(
                "WORKSPACE_CONFLICT",
                "workspace assets conflict with the QA Auto v2 setup contract",
                recovery="resolve the existing QA Auto asset conflict before configuration",
            )
        if workspace_preview["creates"]:
            apply_workspace_init(
                root,
                preview_id=cast(str, workspace_preview["preview_id"]),
                scope_digest=cast(str, workspace_preview["scope_digest"]),
                confirmed=True,
                plugin_root=plugin,
            )

        candidate, settings = _business_config_request(
            root,
            plugin,
            environment_name=environment_name,
            test_url=test_url,
            pingcode_api_url=pingcode_api_url,
            pingcode_project_id=pingcode_project_id,
            credential_alias=credential_alias,
        )

        typer.echo("\n请确认测试环境:")
        typer.echo(f"  Web 测试地址: {settings['test_url']}")
        typer.echo(f"  PingCode 项目: {settings['pingcode_project_display']}")
        typer.echo("  PingCode 凭据: 仅保存到本机钥匙串")
        if not confirm and not typer.confirm("应用以上配置?", default=False):
            typer.echo("未应用环境配置。")
            raise typer.Exit(code=1)

        if skip_credentials and skip_connection_check:
            finalized = _validated_business_config(
                root,
                plugin,
                candidate,
                project_id=settings["pingcode_project_selector"],
            )
            _apply_business_config(root, plugin, finalized)
            typer.echo("\n环境配置已保存。")
            typer.echo("已跳过本机凭据和 PingCode 只读连接检查。")
            typer.echo("未启动浏览器, 未写入 PingCode。")
            return

        credential_store = KeyringCredentialStore()
        credential_service = CredentialAliasService(credential_store)
        alias = settings["credential_alias"]
        if replace_credentials:
            credentials_present = False
        else:
            credential_status = credential_service.status(alias)
            credentials_present = credential_status.credentials_present

        if not credentials_present and not skip_credentials:
            credentials = _prompt_client_credentials()
            credential_service.save(alias, credentials, confirmed=True)
            credentials_present = True
            typer.echo("PingCode 凭据已安全保存。")
        elif credentials_present:
            typer.echo("PingCode 凭据已就绪。")

        if not credentials_present:
            typer.echo("PingCode 尚未连接: 本机凭据尚未配置。")
            typer.echo("环境配置尚未保存, 可配置凭据后重新运行。")
            typer.echo("未启动浏览器, 未写入 PingCode。")
            return
        if skip_connection_check:
            finalized = _validated_business_config(
                root,
                plugin,
                candidate,
                project_id=settings["pingcode_project_selector"],
            )
            _apply_business_config(root, plugin, finalized)
            typer.echo("\n环境配置已保存。")
            typer.echo("PingCode 凭据已就绪, 尚未执行只读连接检查。")
            typer.echo("未启动浏览器, 未写入 PingCode。")
            return

        resolution = asyncio.run(
            _resolve_pingcode_project(
                settings["pingcode_api_url"],
                alias,
                settings["pingcode_project_selector"],
                credential_store,
            )
        )
        connection = resolution.connection
        if (
            connection.state is PingCodeConnectionState.CONNECTED
            and connection.project_visible
            and resolution.project_id is not None
        ):
            finalized = _validated_business_config(
                root,
                plugin,
                candidate,
                project_id=resolution.project_id,
            )
            _apply_business_config(root, plugin, finalized)
            typer.echo("\n环境配置已保存。")
            typer.echo("PingCode 连接成功, 目标项目可见。")
            typer.echo("测试环境已准备好。")
            typer.echo("未启动浏览器, 未写入 PingCode。")
            return
        typer.echo(f"PingCode 尚未连接: {_connection_failure_message(connection)}", err=True)
        typer.echo("本机凭据已保留, 可修正项目代号后重新运行。", err=True)
        typer.echo("未启动浏览器, 未写入 PingCode。", err=True)
        raise typer.Exit(code=3)
    except (
        ConfigV2Error,
        ConfigUpdateError,
        CredentialAliasServiceError,
        RuntimeRootError,
        WorkspaceSetupError,
    ) as exc:
        _business_setup_failure(exc)


@app.command("setup-apply")
def setup_apply(
    preview_id: Annotated[str, typer.Option("--preview-id")],
    scope_digest: Annotated[str, typer.Option("--scope-digest")],
    confirm: Annotated[
        bool,
        typer.Option(
            "--confirm",
            help="Confirm the exact preview ID, digest, and bounded workspace writes.",
        ),
    ] = False,
    workspace_root: WorkspaceRootOption = DEFAULT_PROJECT_PATH,
    plugin_root: PluginRootOption = None,
) -> None:
    """Apply an unchanged, explicitly confirmed v2 workspace initialization preview."""
    root = workspace_root.expanduser().resolve()
    plugin = plugin_root.expanduser().resolve() if plugin_root is not None else None
    try:
        result = apply_workspace_init(
            root,
            preview_id=preview_id,
            scope_digest=scope_digest,
            confirmed=confirm,
            plugin_root=plugin,
        )
        _json_output(
            {
                "schema": "qa-auto.setup-apply/v2",
                **result,
                "pingcode_network_requests": 0,
                "pingcode_writes": 0,
                "secret_values_returned": 0,
            }
        )
    except (RuntimeRootError, WorkspaceSetupError) as exc:
        _local_setup_failure(exc)


@app.command("config-preview")
def config_preview(
    candidate_config: CandidateConfigOption,
    workspace_root: WorkspaceRootOption = DEFAULT_PROJECT_PATH,
    plugin_root: PluginRootOption = None,
) -> None:
    """Validate and preview an exact non-secret qa-auto.yaml replacement."""
    root = workspace_root.expanduser().resolve()
    plugin = plugin_root.expanduser().resolve() if plugin_root is not None else None
    try:
        result = preview_config_update(
            root,
            candidate_config,
            plugin_root=plugin,
        )
        _json_output(
            {
                "schema": "qa-auto.config-preview/v2",
                **result,
                "pingcode_network_requests": 0,
                "pingcode_writes": 0,
                "secret_values_returned": 0,
            }
        )
    except (ConfigUpdateError, ConfigV2Error, RuntimeRootError) as exc:
        _local_setup_failure(exc)


@app.command("config-apply")
def config_apply(
    candidate_config: CandidateConfigOption,
    preview_id: Annotated[str, typer.Option("--preview-id")],
    scope_digest: Annotated[str, typer.Option("--scope-digest")],
    confirm: Annotated[
        bool,
        typer.Option(
            "--confirm",
            help="Confirm the exact candidate diff, preview ID, digest, and local file write.",
        ),
    ] = False,
    workspace_root: WorkspaceRootOption = DEFAULT_PROJECT_PATH,
    plugin_root: PluginRootOption = None,
) -> None:
    """Atomically apply an unchanged, explicitly confirmed config preview."""
    root = workspace_root.expanduser().resolve()
    plugin = plugin_root.expanduser().resolve() if plugin_root is not None else None
    try:
        result = apply_config_update(
            root,
            candidate_config,
            preview_id=preview_id,
            scope_digest=scope_digest,
            confirmed=confirm,
            plugin_root=plugin,
        )
        _json_output(
            {
                "schema": "qa-auto.config-apply/v2",
                **result,
                "pingcode_network_requests": 0,
                "pingcode_writes": 0,
                "secret_values_returned": 0,
            }
        )
    except (ConfigUpdateError, ConfigV2Error, RuntimeRootError) as exc:
        _local_setup_failure(exc)


@app.command("credential-status")
def credential_status(
    workspace_root: WorkspaceRootOption = DEFAULT_PROJECT_PATH,
    plugin_root: PluginRootOption = None,
) -> None:
    """Inspect the configured Keychain alias without returning credential values."""
    root = workspace_root.expanduser().resolve()
    plugin = plugin_root.expanduser().resolve() if plugin_root is not None else None
    try:
        context = resolve_runtime_context(root, plugin_root=plugin)
        result = inspect_pingcode_prerequisites(
            context,
            CredentialAliasService(KeyringCredentialStore()),
        )
        _json_output(
            {
                "schema": "qa-auto.credential-status/v2",
                **result.model_dump(mode="json"),
            }
        )
    except (ConfigV2Error, CredentialAliasServiceError, RuntimeRootError) as exc:
        _local_setup_failure(exc)


@app.command("credential-set")
def credential_set(
    confirmed_alias: Annotated[str, typer.Option("--confirmed-alias")],
    workspace_root: WorkspaceRootOption = DEFAULT_PROJECT_PATH,
    plugin_root: PluginRootOption = None,
) -> None:
    """Save Client Credentials to the exact configured alias using hidden local prompts."""
    root = workspace_root.expanduser().resolve()
    plugin = plugin_root.expanduser().resolve() if plugin_root is not None else None
    try:
        alias = _configured_credential_alias(root, plugin)
        if confirmed_alias != alias:
            raise CredentialAliasServiceError(
                "SCOPE_MISMATCH",
                "credential confirmation does not match the configured alias",
                recovery="review qa-auto.yaml and confirm the exact non-secret alias",
            )
        credentials = _prompt_client_credentials()
        result = CredentialAliasService(KeyringCredentialStore()).save(
            alias,
            credentials,
            confirmed=True,
        )
        _json_output(
            {
                "schema": "qa-auto.credential-write/v2",
                "operation": "saved",
                "credential": result.model_dump(mode="json"),
                "keychain_writes": 1,
                "pingcode_network_requests": 0,
                "pingcode_writes": 0,
                "secret_values_returned": 0,
            }
        )
    except (ConfigV2Error, CredentialAliasServiceError, RuntimeRootError) as exc:
        _local_setup_failure(exc)


@app.command("credential-delete")
def credential_delete(
    confirmed_alias: Annotated[str, typer.Option("--confirmed-alias")],
    workspace_root: WorkspaceRootOption = DEFAULT_PROJECT_PATH,
    plugin_root: PluginRootOption = None,
) -> None:
    """Delete only the exact configured Keychain alias after textual confirmation."""
    root = workspace_root.expanduser().resolve()
    plugin = plugin_root.expanduser().resolve() if plugin_root is not None else None
    try:
        alias = _configured_credential_alias(root, plugin)
        result = CredentialAliasService(KeyringCredentialStore()).delete(
            alias,
            confirmed_alias=confirmed_alias,
        )
        _json_output(
            {
                "schema": "qa-auto.credential-write/v2",
                "operation": "deleted",
                "credential": result.model_dump(mode="json"),
                "keychain_writes": 1,
                "pingcode_network_requests": 0,
                "pingcode_writes": 0,
                "secret_values_returned": 0,
            }
        )
    except (ConfigV2Error, CredentialAliasServiceError, RuntimeRootError) as exc:
        _local_setup_failure(exc)


async def _connect(root: Path, client_id: str, client_secret: SecretStr) -> None:
    issuer = PingCodeClientCredentialsIssuer()
    try:
        credentials = ClientCredentials(client_id=client_id, client_secret=client_secret)
        access_token = await issuer.issue(credentials)
        connection_manager(root).connect(DEFAULT_CONNECTION_ID, credentials, access_token)
        typer.echo("PingCode client credentials and enterprise token were saved to OS Keychain.")
    finally:
        await issuer.close()


@app.command("connect")
def connect(
    client_id: Annotated[
        str | None,
        typer.Option("--client-id", help="PingCode Client Credentials application ID."),
    ] = None,
    project_path: ProjectPathOption = DEFAULT_PROJECT_PATH,
) -> None:
    resolved_client_id = client_id or typer.prompt("PingCode client_id")
    client_secret = SecretStr(
        typer.prompt("PingCode client_secret", hide_input=True, confirmation_prompt=False)
    )
    try:
        asyncio.run(
            _connect(project_path.expanduser().resolve(), resolved_client_id, client_secret)
        )
    except TokenIssueError as exc:
        typer.echo(f"ERROR: {exc}", err=True)
        raise typer.Exit(code=1) from None


@app.command("disconnect")
def disconnect(
    project_path: ProjectPathOption = DEFAULT_PROJECT_PATH,
) -> None:
    connection_manager(project_path.expanduser().resolve()).disconnect(DEFAULT_CONNECTION_ID)
    typer.echo("Local PingCode credentials and token were removed from OS Keychain.")


@app.command("package-check")
def package_check(
    plugin_root: Annotated[
        Path, typer.Option("--plugin-root", file_okay=False)
    ] = DEFAULT_PROJECT_PATH,
) -> None:
    """Inspect the exact distributable plugin set without network or remote side effects."""
    report = inspect_plugin(plugin_root)
    typer.echo(json.dumps(report.to_dict(), ensure_ascii=False, indent=2, sort_keys=True))
    if not report.ok:
        raise typer.Exit(code=1)


@app.command("package-plugin")
def package_plugin(
    output_dir: Annotated[Path, typer.Option("--output-dir", file_okay=False)],
    plugin_root: Annotated[
        Path, typer.Option("--plugin-root", file_okay=False)
    ] = DEFAULT_PROJECT_PATH,
) -> None:
    """Create an atomic staged plugin and deterministic transport archive."""
    root = plugin_root.expanduser().resolve()
    output = output_dir.expanduser().resolve()
    preflight = inspect_plugin(root)
    if not preflight.ok or preflight.plugin_name is None or preflight.plugin_version is None:
        typer.echo(json.dumps(preflight.to_dict(), indent=2, sort_keys=True))
        raise typer.Exit(code=1)
    staged = output / preflight.plugin_name
    safe_version = re.sub(r"[^A-Za-z0-9._-]", "-", preflight.plugin_version)
    archive = output / f"{preflight.plugin_name}-plugin-{safe_version}.zip"
    try:
        staged_report = stage_plugin(root, staged)
        build_plugin_archive(staged, archive)
    except (FileExistsError, OSError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from None
    typer.echo(
        json.dumps(
            {
                **staged_report.to_dict(),
                "staged_path": str(staged),
                "archive_path": str(archive),
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
    )


@app.command("verify-plugin-package")
def verify_plugin_package(
    artifact: Annotated[Path, typer.Argument(help="Staged plugin directory or .zip archive.")],
) -> None:
    """Verify checksums and safe recovery without executing the bundled MCP server."""
    path = artifact.expanduser().resolve()
    try:
        report = verify_staged_plugin(path) if path.is_dir() else verify_plugin_archive(path)
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        raise typer.BadParameter(str(exc)) from None
    typer.echo(json.dumps(report.to_dict(), ensure_ascii=False, indent=2, sort_keys=True))
    if not report.ok:
        raise typer.Exit(code=1)


@app.command("install-codex-plugin")
def install_codex_plugin(
    plugin_root: Annotated[
        Path, typer.Option("--plugin-root", file_okay=False)
    ] = DEFAULT_PROJECT_PATH,
    marketplace_file: Annotated[
        Path,
        typer.Option(
            "--marketplace-file",
            dir_okay=False,
            help="Existing local Marketplace descriptor; it is read-only during install.",
        ),
    ] = DEFAULT_MARKETPLACE_FILE,
    preview_id: Annotated[str | None, typer.Option("--preview-id")] = None,
    scope_digest: Annotated[str | None, typer.Option("--scope-digest")] = None,
    confirm: Annotated[
        bool,
        typer.Option(
            "--confirm",
            help="Confirm the exact preview ID and scope digest before local install.",
        ),
    ] = False,
    review: Annotated[
        bool,
        typer.Option(
            "--review",
            help="Print the exact preview and ask interactively before applying it.",
        ),
    ] = False,
    smoke: Annotated[
        bool,
        typer.Option(
            "--smoke/--skip-mcp-smoke",
            help="Start the installed bundled MCP in a clean temporary workspace.",
        ),
    ] = True,
    smoke_timeout_seconds: Annotated[
        float, typer.Option("--smoke-timeout-seconds", min=1.0, max=300.0)
    ] = 120.0,
    discovery_timeout_seconds: Annotated[
        float, typer.Option("--discovery-timeout-seconds", min=1.0, max=120.0)
    ] = 30.0,
) -> None:
    """Preview or apply an exact local Marketplace install through the Codex CLI."""
    preview = preview_local_plugin_install(plugin_root, marketplace_file)
    if review and confirm:
        raise typer.BadParameter("--review and --confirm cannot be used together")
    if review:
        _json_output(preview.to_dict())
        if not preview.ok:
            raise typer.Exit(code=1)
        if not typer.confirm(
            "Install this exact plugin and local MCP runtime, then start its smoke check?"
        ):
            raise typer.Abort()
        preview_id = preview.preview_id
        scope_digest = preview.scope_digest
        confirm = True
    elif not confirm:
        _json_output(preview.to_dict())
        if not preview.ok:
            raise typer.Exit(code=1)
        return
    if preview_id is None or scope_digest is None:
        raise typer.BadParameter("--preview-id and --scope-digest are required with --confirm")
    try:
        installed = apply_local_plugin_install(
            plugin_root,
            marketplace_file,
            preview_id=preview_id,
            scope_digest=scope_digest,
            confirmed=True,
        )
    except LocalPluginInstallError as exc:
        _json_output(
            {
                "ok": False,
                "code": exc.code,
                "message": str(exc),
                "pingcode_writes": 0,
                "keychain_writes": 0,
            },
            error=True,
        )
        raise typer.Exit(code=1) from None

    smoke_payload: dict[str, object] | None = None
    smoke_ok = True
    if smoke:
        with tempfile.TemporaryDirectory(prefix="qa-auto-installed-mcp-smoke-") as temp:
            report = asyncio.run(
                smoke_plugin_mcp(
                    Path(installed.distribution_path),
                    Path(temp) / "clean-workspace",
                    timeout_seconds=smoke_timeout_seconds,
                )
            )
        smoke_payload = report.to_dict()
        smoke_ok = report.ok
    with tempfile.TemporaryDirectory(prefix="qa-auto-installed-skill-discovery-") as temp:
        discovery_cwd = Path(temp) / "clean-workspace"
        discovery_cwd.mkdir()
        discovery = discover_codex_plugin_skills(
            discovery_cwd,
            installed.plugin_name,
            installed.plugin_version,
            timeout_seconds=discovery_timeout_seconds,
        )
    overall_ok = smoke_ok and discovery.ok
    _json_output(
        {
            "ok": overall_ok,
            "preview": preview.to_dict(),
            "install": installed.to_dict(),
            "mcp_smoke": smoke_payload,
            "skill_discovery": discovery.to_dict(),
        }
    )
    if not overall_ok:
        raise typer.Exit(code=1)


@app.command("smoke-codex-plugin")
def smoke_codex_plugin(
    plugin_root: Annotated[Path, typer.Argument(file_okay=False)],
    workspace_root: Annotated[
        Path | None,
        typer.Option(
            "--workspace-root",
            file_okay=False,
            help="Existing clean workspace; omitted uses an isolated temporary directory.",
        ),
    ] = None,
    timeout_seconds: Annotated[
        float, typer.Option("--timeout-seconds", min=1.0, max=300.0)
    ] = 120.0,
) -> None:
    """Start a packaged MCP server and verify its installation boundary without remote calls."""
    if workspace_root is None:
        with tempfile.TemporaryDirectory(prefix="qa-auto-mcp-smoke-") as temp:
            report = asyncio.run(
                smoke_plugin_mcp(
                    plugin_root,
                    Path(temp) / "clean-workspace",
                    timeout_seconds=timeout_seconds,
                )
            )
    else:
        report = asyncio.run(
            smoke_plugin_mcp(
                plugin_root,
                workspace_root,
                timeout_seconds=timeout_seconds,
            )
        )
    _json_output(report.to_dict())
    if not report.ok:
        raise typer.Exit(code=1)


def _framework(value: str) -> FrameworkKind:
    if value not in {"pytest", "playwright", "junit"}:
        raise typer.BadParameter("framework must be pytest, playwright, or junit")
    return cast(FrameworkKind, value)


@app.command("plan-run")
def plan_run(
    framework: Annotated[str, typer.Option("--framework")],
    project_path: ProjectPathOption = DEFAULT_PROJECT_PATH,
    selection: Annotated[str | None, typer.Option("--selection")] = None,
    environment: Annotated[str, typer.Option("--environment")] = "local",
    revision: Annotated[str, typer.Option("--revision")] = "unversioned",
) -> None:
    """Read-only preview of the exact configured local test scope and side effects."""
    root = project_path.expanduser().resolve()
    preview = AutomationService(state_database(root, read_only=True), root).preview(
        framework=_framework(framework),
        selection=selection,
        environment=environment,
        revision=revision,
    )
    typer.echo(preview.model_dump_json(indent=2))


@app.command("run")
def run_automation(
    framework: Annotated[str, typer.Option("--framework")],
    confirmed_scope_id: Annotated[str, typer.Option("--confirmed-scope-id")],
    confirm: Annotated[
        bool,
        typer.Option(
            "--confirm",
            help="Confirm this exact scope and its local process/filesystem/SQLite side effects.",
        ),
    ] = False,
    project_path: ProjectPathOption = DEFAULT_PROJECT_PATH,
    selection: Annotated[str | None, typer.Option("--selection")] = None,
    environment: Annotated[str, typer.Option("--environment")] = "local",
    revision: Annotated[str, typer.Option("--revision")] = "unversioned",
) -> None:
    """Execute confirmed project-owned tests and create a local immutable report."""
    root = project_path.expanduser().resolve()
    run, report_path = AutomationService(state_database(root), root).execute(
        framework=_framework(framework),
        confirmed_scope_id=confirmed_scope_id,
        confirmed=confirm,
        selection=selection,
        environment=environment,
        revision=revision,
    )
    typer.echo(
        json.dumps(
            {
                "run_id": run.run_id,
                "status": run.status.value,
                "totals": {**run.totals.model_dump(), "total": run.totals.total},
                "report_path": report_path.as_posix(),
                "pingcode_write": "disabled",
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
    )


@app.command("get-test-run")
def get_test_run(
    run_id: Annotated[str, typer.Argument(help="Immutable local QA Auto run ID.")],
    project_path: ProjectPathOption = DEFAULT_PROJECT_PATH,
) -> None:
    """Read local run metadata and report/publish state without side effects."""
    root = project_path.expanduser().resolve()
    typer.echo(
        json.dumps(
            AutomationService(state_database(root, read_only=True), root).get(run_id),
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
    )


@app.command("cancel-run")
def cancel_run(
    run_id: Annotated[str, typer.Argument(help="Currently running local QA Auto run ID.")],
    confirmed_run_id: Annotated[str, typer.Option("--confirmed-run-id")],
    project_path: ProjectPathOption = DEFAULT_PROJECT_PATH,
) -> None:
    """Request cancellation; requires an exact run ID confirmation and has process side effects."""
    root = project_path.expanduser().resolve()
    cancelled = AutomationService(state_database(root), root).cancel(
        run_id, confirmed_run_id=confirmed_run_id
    )
    typer.echo(json.dumps({"run_id": run_id, "cancel_signal_sent": cancelled}))


@app.command("list-regression-bugs")
def list_regression_bugs(
    project_path: ProjectPathOption = DEFAULT_PROJECT_PATH,
) -> None:
    """Report the disabled/no-guess live Bug-query boundary or mock-ready contract."""
    root = project_path.expanduser().resolve()
    result = RegressionService(
        state_database(root, read_only=True),
        root,
    ).list_bug_candidates()
    typer.echo(result.model_dump_json(indent=2))


@app.command("plan-regression")
def plan_regression(
    work_item_id: Annotated[str, typer.Argument(help="Selected stable PingCode work-item ID.")],
    profile: Annotated[str, typer.Option("--profile")],
    project_path: ProjectPathOption = DEFAULT_PROJECT_PATH,
    work_item_identifier: Annotated[str | None, typer.Option("--identifier")] = None,
    environment: Annotated[str, typer.Option("--environment")] = "local",
    revision: Annotated[str, typer.Option("--revision")] = "unversioned",
) -> None:
    """Read-only preview of an exact configured local Bug regression scope."""
    root = project_path.expanduser().resolve()
    preview = RegressionService(state_database(root, read_only=True), root).preview(
        work_item_id=work_item_id,
        work_item_identifier=work_item_identifier,
        profile=profile,
        environment=environment,
        revision=revision,
    )
    typer.echo(preview.model_dump_json(indent=2))


@app.command("regress")
def regress(
    work_item_id: Annotated[str, typer.Argument(help="Selected stable PingCode work-item ID.")],
    profile: Annotated[str, typer.Option("--profile")],
    confirmed_scope_id: Annotated[str, typer.Option("--confirmed-scope-id")],
    confirm: Annotated[
        bool,
        typer.Option(
            "--confirm",
            help="Confirm the exact regression scope and local process/filesystem/SQLite effects.",
        ),
    ] = False,
    project_path: ProjectPathOption = DEFAULT_PROJECT_PATH,
    work_item_identifier: Annotated[str | None, typer.Option("--identifier")] = None,
    environment: Annotated[str, typer.Option("--environment")] = "local",
    revision: Annotated[str, typer.Option("--revision")] = "unversioned",
) -> None:
    """Execute a confirmed local Bug regression; remote publication stays disabled."""
    root = project_path.expanduser().resolve()
    result = RegressionService(state_database(root), root).execute(
        work_item_id=work_item_id,
        work_item_identifier=work_item_identifier,
        profile=profile,
        confirmed_scope_id=confirmed_scope_id,
        confirmed=confirm,
        environment=environment,
        revision=revision,
    )
    typer.echo(result.model_dump_json(indent=2))


@app.command("preview-defects")
def preview_defects(
    run_id: Annotated[str, typer.Argument(help="Terminal local QA Auto run ID.")],
    project_path: ProjectPathOption = DEFAULT_PROJECT_PATH,
    dedup_window: Annotated[str | None, typer.Option("--dedup-window")] = None,
) -> None:
    """Read-only preview of redacted, deduplicated local defect drafts."""
    root = project_path.expanduser().resolve()
    preview = DefectDraftService(state_database(root, read_only=True), root).preview(
        run_id,
        dedup_window=dedup_window,
    )
    typer.echo(preview.model_dump_json(indent=2))


@app.command("record-defects")
def record_defects(
    run_id: Annotated[str, typer.Argument(help="Terminal local QA Auto run ID.")],
    confirmed_preview_id: Annotated[str, typer.Option("--confirmed-preview-id")],
    confirm: Annotated[
        bool,
        typer.Option("--confirm", help="Confirm local SQLite draft and audit side effects."),
    ] = False,
    project_path: ProjectPathOption = DEFAULT_PROJECT_PATH,
    dedup_window: Annotated[str | None, typer.Option("--dedup-window")] = None,
) -> None:
    """Record confirmed drafts locally; never create a PingCode defect."""
    root = project_path.expanduser().resolve()
    result = DefectDraftService(state_database(root), root).record(
        run_id,
        confirmed_preview_id=confirmed_preview_id,
        confirmed=confirm,
        dedup_window=dedup_window,
    )
    typer.echo(result.model_dump_json(indent=2))


def main() -> None:
    app()


if __name__ == "__main__":
    main()
