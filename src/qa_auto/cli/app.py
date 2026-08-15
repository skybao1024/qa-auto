from __future__ import annotations

import asyncio
import json
import platform
import re
import sys
import zipfile
from pathlib import Path
from typing import Annotated, cast

import typer
from pydantic import SecretStr, ValidationError

from qa_auto.auth.client_credentials import PingCodeClientCredentialsIssuer, TokenIssueError
from qa_auto.auth.keychain import KeyringCredentialStore
from qa_auto.auth.tokens import ClientCredentials
from qa_auto.config import FrameworkKind, default_config, load_config, write_config
from qa_auto.defects.service import DefectDraftService
from qa_auto.packaging import (
    build_plugin_archive,
    inspect_plugin,
    stage_plugin,
    verify_plugin_archive,
    verify_staged_plugin,
)
from qa_auto.regression.service import RegressionService
from qa_auto.runtime import DEFAULT_CONNECTION_ID, connection_manager, state_database
from qa_auto.services.automation import AutomationService

app = typer.Typer(no_args_is_help=True, help="QA Auto local setup and diagnostics.")
DEFAULT_PROJECT_PATH = Path.cwd()
ProjectPathOption = Annotated[Path, typer.Option("--project-path", file_okay=False)]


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
    try:
        state_path.mkdir(parents=True, exist_ok=True)
        checks["state_directory"] = {"ok": state_path.is_dir(), "path": str(state_path)}
    except OSError as exc:
        checks["state_directory"] = {"ok": False, "error_type": type(exc).__name__}
    checks["pingcode_connection"] = (
        connection_manager(root).status(DEFAULT_CONNECTION_ID).model_dump(mode="json")
    )
    typer.echo(json.dumps(checks, ensure_ascii=False, indent=2, sort_keys=True))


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
    preview = AutomationService(state_database(root), root).preview(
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
            AutomationService(state_database(root), root).get(run_id),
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
    result = RegressionService(state_database(root), root).list_bug_candidates()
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
    preview = RegressionService(state_database(root), root).preview(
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
    preview = DefectDraftService(state_database(root), root).preview(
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
