from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
from time import monotonic
from typing import Any, TextIO

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from qa_auto.packaging import (
    PackageReport,
    build_plugin_recovery_archive,
    inspect_plugin,
    stage_plugin,
    verify_declared_plugin,
    verify_plugin_recovery_archive,
    verify_staged_plugin,
)

DEFAULT_MARKETPLACE_FILE = Path("~/.agents/plugins/marketplace.json")
REQUIRED_SMOKE_TOOLS = frozenset(
    {
        "check_pingcode_connection",
        "apply_web_automation_generation",
        "get_workspace_status",
        "preview_web_automation_generation",
        "preview_workspace_init",
        "validate_config",
    }
)
DISABLED_SMOKE_TOOLS = frozenset({"apply_case_sync"})
MCP_RUNTIME_COMMAND = "qa-auto-mcp"
BROWSER_INSTALL_COMMAND = "qa-auto"
EXPECTED_QA_AUTO_SKILLS = (
    "generate-test-cases",
    "regress-pingcode-defect",
    "run-and-submit-bugs",
    "run-automation",
    "setup-qa-auto",
    "submit-pingcode-bugs",
)
_ROOT_ENVIRONMENT_KEYS = frozenset(
    {
        "PYTHONPATH",
        "VIRTUAL_ENV",
        "QA_AUTO_PLUGIN_ROOT",
        "QA_AUTO_PROJECT_ROOT",
        "QA_AUTO_STATE_DIR",
        "QA_AUTO_STATE_ROOT",
        "QA_AUTO_WORKSPACE_ROOT",
    }
)
_SAFE_CHILD_ENVIRONMENT_KEYS = frozenset(
    {
        "HOME",
        "LANG",
        "LC_ALL",
        "PATH",
        "SSL_CERT_DIR",
        "SSL_CERT_FILE",
        "TMPDIR",
        "UV_CACHE_DIR",
        "UV_PYTHON",
    }
)
_NETWORK_INSTALL_ENVIRONMENT_KEYS = frozenset(
    {
        "ALL_PROXY",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "all_proxy",
        "http_proxy",
        "https_proxy",
        "no_proxy",
    }
)


class LocalPluginInstallError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class LocalPluginInstallPreview:
    ok: bool
    preview_id: str | None
    scope_digest: str | None
    operation: str | None
    plugin_name: str | None
    plugin_version: str | None
    package_digest: str | None
    marketplace_name: str | None
    marketplace_file: str
    distribution_path: str | None
    current_version: str | None
    current_package_digest: str | None
    backup_archive: str | None
    codex_selector: str | None
    runtime_command: str | None
    runtime_requirements_sha256: str | None
    findings: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "findings": list(self.findings),
            "side_effects": {
                "marketplace_manifest_writes": 0,
                "codex_plugin_install": bool(self.ok),
                "uv_tool_runtime_install": bool(self.ok),
                "chromium_runtime_install": bool(self.ok),
                "mcp_smoke": False,
                "pingcode_network_requests": 0,
                "pingcode_writes": 0,
                "keychain_writes": 0,
            },
        }


@dataclass(frozen=True)
class LocalPluginInstallResult:
    operation: str
    plugin_name: str
    plugin_version: str
    package_digest: str
    distribution_path: str
    backup_archive: str | None
    codex_selector: str
    runtime_command: str
    runtime_executable: str

    def to_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "codex_plugin_add": "succeeded",
            "uv_tool_runtime_install": "succeeded",
            "chromium_runtime_install": "succeeded",
            "marketplace_manifest_writes": 0,
            "pingcode_network_requests": 0,
            "pingcode_writes": 0,
            "keychain_writes": 0,
            "new_codex_task_required": True,
            "desktop_restart_required": True,
        }


@dataclass(frozen=True)
class McpSmokeReport:
    ok: bool
    plugin_name: str | None
    plugin_version: str | None
    package_digest: str | None
    tool_count: int
    required_tools: tuple[str, ...]
    missing_required_tools: tuple[str, ...]
    disabled_tools_present: tuple[str, ...]
    plugin_root_unchanged: bool
    workspace_root_unchanged: bool
    root_isolation_verified: bool
    findings: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "required_tools": list(self.required_tools),
            "missing_required_tools": list(self.missing_required_tools),
            "disabled_tools_present": list(self.disabled_tools_present),
            "findings": list(self.findings),
            "mcp_protocol": "stdio",
            "pingcode_network_requests": 0,
            "pingcode_writes": 0,
            "keychain_writes": 0,
            "browser_starts": 0,
        }


@dataclass(frozen=True)
class SkillDiscoveryReport:
    ok: bool
    plugin_name: str
    plugin_version: str
    cwd: str
    app_server_executable: str | None
    app_server_user_agent: str | None
    expected_skills: tuple[str, ...]
    discovered_skills: tuple[str, ...]
    missing_skills: tuple[str, ...]
    unexpected_skills: tuple[str, ...]
    disabled_skills: tuple[str, ...]
    stale_version_skills: tuple[str, ...]
    invalid_interface_skills: tuple[str, ...]
    skill_paths: tuple[str, ...]
    protocol_errors: tuple[str, ...]
    findings: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "expected_skills": list(self.expected_skills),
            "discovered_skills": list(self.discovered_skills),
            "missing_skills": list(self.missing_skills),
            "unexpected_skills": list(self.unexpected_skills),
            "disabled_skills": list(self.disabled_skills),
            "stale_version_skills": list(self.stale_version_skills),
            "invalid_interface_skills": list(self.invalid_interface_skills),
            "skill_paths": list(self.skill_paths),
            "protocol_errors": list(self.protocol_errors),
            "findings": list(self.findings),
            "independent_entry_count": len(self.discovered_skills),
            "app_server_force_reload": True,
            "fresh_app_server_process": True,
            "pingcode_network_requests": 0,
            "pingcode_writes": 0,
            "keychain_writes": 0,
            "browser_starts": 0,
        }


CodexPluginInstaller = Callable[[str], None]
PluginRuntimeInstaller = Callable[[Path], str]
CodexSkillListRequester = Callable[[Path, float], dict[str, Any]]


def _load_object(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return payload


def _marketplace_root(marketplace_file: Path) -> Path:
    if (
        marketplace_file.parent.name != "plugins"
        or marketplace_file.parent.parent.name != ".agents"
    ):
        raise ValueError("marketplace file must be <root>/.agents/plugins/marketplace.json")
    return marketplace_file.parent.parent.parent


def _safe_version(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "-", value)


def _scope_digest(payload: dict[str, Any]) -> str:
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _runtime_requirements_digest(plugin_root: Path) -> str | None:
    path = plugin_root / "runtime-requirements.txt"
    try:
        if path.is_symlink() or not path.is_file():
            return None
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _invalid_preview(
    *,
    marketplace_file: Path,
    report: PackageReport,
    findings: list[str],
    marketplace_name: str | None = None,
    distribution_path: Path | None = None,
    current_report: PackageReport | None = None,
) -> LocalPluginInstallPreview:
    return LocalPluginInstallPreview(
        ok=False,
        preview_id=None,
        scope_digest=None,
        operation=None,
        plugin_name=report.plugin_name,
        plugin_version=report.plugin_version,
        package_digest=report.package_digest,
        marketplace_name=marketplace_name,
        marketplace_file=str(marketplace_file),
        distribution_path=str(distribution_path) if distribution_path is not None else None,
        current_version=current_report.plugin_version if current_report is not None else None,
        current_package_digest=(
            current_report.package_digest if current_report is not None else None
        ),
        backup_archive=None,
        codex_selector=None,
        runtime_command=MCP_RUNTIME_COMMAND,
        runtime_requirements_sha256=None,
        findings=tuple(sorted(set(findings))),
    )


def preview_local_plugin_install(
    plugin_root: Path,
    marketplace_file: Path = DEFAULT_MARKETPLACE_FILE,
) -> LocalPluginInstallPreview:
    source = plugin_root.expanduser().resolve()
    descriptor = marketplace_file.expanduser().resolve()
    report = inspect_plugin(source)
    findings = list(report.findings)
    if not report.ok or report.plugin_name is None:
        return _invalid_preview(
            marketplace_file=descriptor,
            report=report,
            findings=findings,
        )

    marketplace_name: str | None = None
    target: Path | None = None
    try:
        marketplace = _load_object(descriptor)
        marketplace_root = _marketplace_root(descriptor)
        raw_name = marketplace.get("name")
        if not isinstance(raw_name, str) or not raw_name:
            raise ValueError("marketplace name is missing")
        marketplace_name = raw_name
        plugins = marketplace.get("plugins")
        if not isinstance(plugins, list):
            raise ValueError("marketplace plugins must be a list")
        matches = [
            item
            for item in plugins
            if isinstance(item, dict) and item.get("name") == report.plugin_name
        ]
        if len(matches) != 1:
            raise ValueError("marketplace must declare the plugin exactly once")
        source_spec = matches[0].get("source")
        if not isinstance(source_spec, dict) or source_spec.get("source") != "local":
            raise ValueError("plugin install supports only an existing local marketplace source")
        raw_path = source_spec.get("path")
        if not isinstance(raw_path, str) or not raw_path:
            raise ValueError("local marketplace plugin path is missing")
        candidate = Path(raw_path)
        target = (
            candidate.expanduser().resolve()
            if candidate.is_absolute()
            else (marketplace_root / candidate).resolve()
        )
        if not target.is_relative_to(marketplace_root):
            raise ValueError("local marketplace plugin path escapes its marketplace root")
        if target.name != report.plugin_name:
            raise ValueError("local marketplace plugin path must end with the plugin name")
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        findings.append(str(exc))
        return _invalid_preview(
            marketplace_file=descriptor,
            report=report,
            findings=findings,
            marketplace_name=marketplace_name,
            distribution_path=target,
        )

    current_report: PackageReport | None = None
    if target.exists():
        current_report = verify_staged_plugin(target)
        if not current_report.ok:
            current_report = verify_declared_plugin(target)
            if not current_report.ok:
                findings.extend(
                    f"existing distribution is invalid: {finding}"
                    for finding in current_report.findings
                )
    if findings:
        return _invalid_preview(
            marketplace_file=descriptor,
            report=report,
            findings=findings,
            marketplace_name=marketplace_name,
            distribution_path=target,
            current_report=current_report,
        )

    if current_report is None:
        operation = "install"
    elif current_report.package_digest == report.package_digest:
        operation = "reinstall"
    else:
        operation = "update"
        if current_report.plugin_version == report.plugin_version:
            findings.append(
                "plugin content changed without a version change; update the cachebuster first"
            )
    if findings:
        return _invalid_preview(
            marketplace_file=descriptor,
            report=report,
            findings=findings,
            marketplace_name=marketplace_name,
            distribution_path=target,
            current_report=current_report,
        )

    backup: Path | None = None
    if operation == "update" and current_report is not None:
        assert current_report.plugin_version is not None
        assert current_report.package_digest is not None
        backup = (
            target.parent
            / ".qa-auto-plugin-backups"
            / (
                f"{report.plugin_name}-plugin-"
                f"{_safe_version(current_report.plugin_version)}-"
                f"{current_report.package_digest[:12]}.zip"
            )
        )
    selector = f"{report.plugin_name}@{marketplace_name}"
    runtime_requirements_sha256 = _runtime_requirements_digest(source)
    if runtime_requirements_sha256 is None:
        findings.append("runtime requirements are missing or unsafe")
        return _invalid_preview(
            marketplace_file=descriptor,
            report=report,
            findings=findings,
            marketplace_name=marketplace_name,
            distribution_path=target,
            current_report=current_report,
        )
    scope = {
        "operation": operation,
        "plugin_name": report.plugin_name,
        "plugin_version": report.plugin_version,
        "package_digest": report.package_digest,
        "marketplace_name": marketplace_name,
        "marketplace_file": str(descriptor),
        "distribution_path": str(target),
        "current_version": (current_report.plugin_version if current_report is not None else None),
        "current_package_digest": (
            current_report.package_digest if current_report is not None else None
        ),
        "backup_archive": str(backup) if backup is not None else None,
        "codex_selector": selector,
        "runtime_command": MCP_RUNTIME_COMMAND,
        "runtime_requirements_sha256": runtime_requirements_sha256,
    }
    digest = _scope_digest(scope)
    return LocalPluginInstallPreview(
        ok=True,
        preview_id=f"plugin-install-{digest[:16]}",
        scope_digest=digest,
        operation=operation,
        plugin_name=report.plugin_name,
        plugin_version=report.plugin_version,
        package_digest=report.package_digest,
        marketplace_name=marketplace_name,
        marketplace_file=str(descriptor),
        distribution_path=str(target),
        current_version=(current_report.plugin_version if current_report is not None else None),
        current_package_digest=(
            current_report.package_digest if current_report is not None else None
        ),
        backup_archive=str(backup) if backup is not None else None,
        codex_selector=selector,
        runtime_command=MCP_RUNTIME_COMMAND,
        runtime_requirements_sha256=runtime_requirements_sha256,
        findings=(),
    )


def _runtime_install_environment() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if key in (_SAFE_CHILD_ENVIRONMENT_KEYS | _NETWORK_INSTALL_ENVIRONMENT_KEYS)
        and key not in _ROOT_ENVIRONMENT_KEYS
    }


def _managed_tool_command(
    uv: str,
    name: str,
    environment: dict[str, str],
    *,
    error_code: str,
) -> str:
    try:
        completed = subprocess.run(  # noqa: S603 - exact trusted uv argv
            [uv, "tool", "dir", "--bin"],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
            env=environment,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LocalPluginInstallError(
            error_code,
            f"the managed uv tool command directory could not be resolved: {type(exc).__name__}",
        ) from None
    lines = completed.stdout.splitlines()
    if completed.returncode != 0 or len(lines) != 1:
        raise LocalPluginInstallError(
            error_code,
            "the managed uv tool command directory is unavailable",
        )
    command_root = Path(lines[0]).expanduser()
    if not command_root.is_absolute() or not command_root.is_dir():
        raise LocalPluginInstallError(
            error_code,
            "the managed uv tool command directory is unsafe or missing",
        )
    executable = shutil.which(name, path=str(command_root))
    if executable is None:
        raise LocalPluginInstallError(
            error_code,
            f"the prepared {name} command is not available in the managed uv tool runtime",
        )
    resolved = Path(executable).resolve()
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise LocalPluginInstallError(
            error_code,
            f"the prepared {name} command is not executable",
        )
    return str(resolved)


def _install_uv_tool_runtime(plugin_root: Path) -> str:
    uv = shutil.which("uv")
    if uv is None:
        raise LocalPluginInstallError(
            "MCP_RUNTIME_INSTALL_FAILED",
            "uv is required to prepare the QA Auto MCP runtime",
        )
    requirements = plugin_root / "runtime-requirements.txt"
    try:
        completed = subprocess.run(  # noqa: S603 - exact local trusted argv
            [
                uv,
                "tool",
                "install",
                "--force",
                "--with-requirements",
                str(requirements),
                str(plugin_root),
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=300,
            env=_runtime_install_environment(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LocalPluginInstallError(
            "MCP_RUNTIME_INSTALL_FAILED",
            f"QA Auto MCP runtime preparation did not complete: {type(exc).__name__}",
        ) from None
    if completed.returncode != 0:
        raise LocalPluginInstallError(
            "MCP_RUNTIME_INSTALL_FAILED",
            f"QA Auto MCP runtime preparation exited with status {completed.returncode}",
        )
    browser_environment = _runtime_install_environment()
    browser_environment["PLAYWRIGHT_BROWSERS_PATH"] = "0"
    browser_installer = _managed_tool_command(
        uv,
        BROWSER_INSTALL_COMMAND,
        browser_environment,
        error_code="BROWSER_RUNTIME_INSTALL_FAILED",
    )
    try:
        browser_completed = subprocess.run(  # noqa: S603 - exact managed argv, no shell
            [browser_installer, "browser-runtime-install"],
            check=False,
            capture_output=True,
            text=True,
            timeout=900,
            env=browser_environment,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LocalPluginInstallError(
            "BROWSER_RUNTIME_INSTALL_FAILED",
            f"QA Auto Chromium preparation did not complete: {type(exc).__name__}",
        ) from None
    if browser_completed.returncode != 0:
        raise LocalPluginInstallError(
            "BROWSER_RUNTIME_INSTALL_FAILED",
            f"QA Auto Chromium preparation exited with status {browser_completed.returncode}",
        )
    return _managed_tool_command(
        uv,
        MCP_RUNTIME_COMMAND,
        browser_environment,
        error_code="MCP_RUNTIME_INSTALL_FAILED",
    )


def _run_codex_plugin_add(selector: str) -> None:
    executable = shutil.which("codex")
    if executable is None:
        raise LocalPluginInstallError(
            "CODEX_PLUGIN_ADD_FAILED",
            "Codex CLI is not available on PATH",
        )
    try:
        completed = subprocess.run(  # noqa: S603 - exact argv, no shell expansion
            [executable, "plugin", "add", selector, "--json"],
            check=False,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LocalPluginInstallError(
            "CODEX_PLUGIN_ADD_FAILED",
            f"Codex plugin install did not complete: {type(exc).__name__}",
        ) from None
    if completed.returncode != 0:
        raise LocalPluginInstallError(
            "CODEX_PLUGIN_ADD_FAILED",
            f"Codex plugin install exited with status {completed.returncode}",
        )


def _codex_app_server_executable() -> str | None:
    for candidate in (
        Path("/Applications/ChatGPT.app/Contents/Resources/codex"),
        Path("/Applications/Codex.app/Contents/Resources/codex"),
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return shutil.which("codex")


def _read_app_server_skill_list(cwd: Path, timeout_seconds: float) -> dict[str, Any]:
    executable = _codex_app_server_executable()
    if executable is None:
        raise LocalPluginInstallError(
            "CODEX_SKILL_DISCOVERY_FAILED",
            "Codex CLI is not available on PATH",
        )
    process = subprocess.Popen(  # noqa: S603 - exact local trusted argv
        [executable, "app-server", "--stdio"],
        cwd=cwd,
        env=_runtime_install_environment(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    if process.stdin is None or process.stdout is None or process.stderr is None:
        process.kill()
        raise LocalPluginInstallError(
            "CODEX_SKILL_DISCOVERY_FAILED",
            "Codex App Server stdio was not available",
        )

    stdout_queue: Queue[str | None] = Queue()
    stderr_lines: list[str] = []

    def collect_stdout(stream: TextIO) -> None:
        try:
            for line in stream:
                stdout_queue.put(line)
        finally:
            stdout_queue.put(None)

    def drain_stderr(stream: TextIO) -> None:
        for line in stream:
            stderr_lines.append(line.rstrip())

    stdout_thread = Thread(
        target=collect_stdout,
        args=(process.stdout,),
        daemon=True,
    )
    stderr_thread = Thread(
        target=drain_stderr,
        args=(process.stderr,),
        daemon=True,
    )
    stdout_thread.start()
    stderr_thread.start()
    requests = (
        {
            "id": 1,
            "method": "initialize",
            "params": {
                "clientInfo": {
                    "name": "qa-auto-installed-skill-discovery",
                    "version": "1.0.0",
                },
                "capabilities": {},
            },
        },
        {
            "id": 2,
            "method": "skills/list",
            "params": {"cwds": [str(cwd)], "forceReload": True},
        },
    )
    deadline = monotonic() + timeout_seconds
    app_server_user_agent: str | None = None
    try:
        for request in requests:
            process.stdin.write(
                json.dumps(request, ensure_ascii=False, separators=(",", ":")) + "\n"
            )
        process.stdin.flush()
        while True:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError("Codex App Server skill discovery timed out")
            try:
                line = stdout_queue.get(timeout=remaining)
            except Empty:
                raise TimeoutError("Codex App Server skill discovery timed out") from None
            if line is None:
                raise ValueError("Codex App Server exited before returning skills/list")
            message = json.loads(line)
            if not isinstance(message, dict):
                continue
            if message.get("id") == 1:
                if "error" in message:
                    raise ValueError("Codex App Server initialization failed")
                initialization = message.get("result")
                if isinstance(initialization, dict):
                    raw_user_agent = initialization.get("userAgent")
                    if isinstance(raw_user_agent, str):
                        app_server_user_agent = raw_user_agent
            if message.get("id") != 2:
                continue
            if "error" in message:
                raise ValueError("Codex App Server skills/list failed")
            result = message.get("result")
            if not isinstance(result, dict):
                raise ValueError("Codex App Server skills/list returned an invalid result")
            result["_qa_auto_app_server_executable"] = executable
            result["_qa_auto_app_server_user_agent"] = app_server_user_agent
            return result
    finally:
        try:
            process.stdin.close()
        except BrokenPipeError:
            pass
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        stdout_thread.join(timeout=1)
        stderr_thread.join(timeout=1)


def _build_skill_discovery_report(
    payload: dict[str, Any],
    *,
    cwd: Path,
    plugin_name: str,
    plugin_version: str,
    expected_skills: tuple[str, ...] = EXPECTED_QA_AUTO_SKILLS,
) -> SkillDiscoveryReport:
    expected = frozenset(expected_skills)
    findings: list[str] = []
    protocol_errors: list[str] = []
    records: list[dict[str, Any]] = []
    entries = payload.get("data")
    selected: dict[str, Any] | None = None
    if isinstance(entries, list):
        for entry in entries:
            if isinstance(entry, dict) and entry.get("cwd") == str(cwd):
                selected = entry
                break
    if selected is None:
        findings.append("skills/list did not return the requested working directory")
    else:
        raw_errors = selected.get("errors")
        if isinstance(raw_errors, list):
            for error in raw_errors:
                if isinstance(error, dict):
                    message = error.get("message")
                    path = error.get("path")
                    if isinstance(message, str):
                        protocol_errors.append(
                            f"{path}: {message}" if isinstance(path, str) else message
                        )
                elif isinstance(error, str):
                    protocol_errors.append(error)
        raw_skills = selected.get("skills")
        if isinstance(raw_skills, list):
            prefix = f"{plugin_name}:"
            records = [
                skill
                for skill in raw_skills
                if isinstance(skill, dict)
                and isinstance(skill.get("name"), str)
                and skill["name"].startswith(prefix)
            ]
        else:
            findings.append("skills/list returned no skill array")

    discovered: list[str] = []
    disabled: list[str] = []
    stale: list[str] = []
    invalid_interfaces: list[str] = []
    paths: list[str] = []
    prefix = f"{plugin_name}:"
    for record in records:
        full_name = record["name"]
        short_name = full_name.removeprefix(prefix)
        discovered.append(short_name)
        if record.get("enabled") is not True:
            disabled.append(short_name)
        interface = record.get("interface")
        if not isinstance(interface, dict) or not all(
            isinstance(interface.get(key), str) and interface[key]
            for key in ("displayName", "shortDescription", "defaultPrompt")
        ):
            invalid_interfaces.append(short_name)
        raw_path = record.get("path")
        if not isinstance(raw_path, str):
            stale.append(short_name)
            continue
        paths.append(raw_path)
        expected_tail = (
            plugin_name,
            plugin_version,
            "skills",
            short_name,
            "SKILL.md",
        )
        if tuple(Path(raw_path).parts[-5:]) != expected_tail:
            stale.append(short_name)

    discovered_set = frozenset(discovered)
    missing = sorted(expected - discovered_set)
    unexpected = sorted(discovered_set - expected)
    if len(records) != len(discovered_set):
        findings.append("skills/list returned duplicate QA Auto command names")
    if missing:
        findings.append("installed QA Auto commands are missing")
    if unexpected:
        findings.append("installed QA Auto commands differ from the frozen catalog")
    if disabled:
        findings.append("one or more installed QA Auto commands are disabled")
    if stale:
        findings.append("one or more QA Auto commands resolve to a stale plugin version")
    if invalid_interfaces:
        findings.append("one or more QA Auto commands lack complete UI metadata")
    if protocol_errors:
        findings.append("Codex reported Skill parsing errors")
    ok = (
        len(records) == len(expected)
        and discovered_set == expected
        and not disabled
        and not stale
        and not invalid_interfaces
        and not protocol_errors
        and not findings
    )
    return SkillDiscoveryReport(
        ok=ok,
        plugin_name=plugin_name,
        plugin_version=plugin_version,
        cwd=str(cwd),
        app_server_executable=(
            payload["_qa_auto_app_server_executable"]
            if isinstance(payload.get("_qa_auto_app_server_executable"), str)
            else None
        ),
        app_server_user_agent=(
            payload["_qa_auto_app_server_user_agent"]
            if isinstance(payload.get("_qa_auto_app_server_user_agent"), str)
            else None
        ),
        expected_skills=tuple(sorted(expected)),
        discovered_skills=tuple(sorted(discovered_set)),
        missing_skills=tuple(missing),
        unexpected_skills=tuple(unexpected),
        disabled_skills=tuple(sorted(set(disabled))),
        stale_version_skills=tuple(sorted(set(stale))),
        invalid_interface_skills=tuple(sorted(set(invalid_interfaces))),
        skill_paths=tuple(sorted(set(paths))),
        protocol_errors=tuple(sorted(set(protocol_errors))),
        findings=tuple(sorted(set(findings))),
    )


def discover_codex_plugin_skills(
    cwd: Path,
    plugin_name: str,
    plugin_version: str,
    *,
    timeout_seconds: float = 30.0,
    requester: CodexSkillListRequester | None = None,
) -> SkillDiscoveryReport:
    working_directory = cwd.expanduser().resolve()
    run_request = requester or _read_app_server_skill_list
    try:
        payload = run_request(working_directory, timeout_seconds)
    except Exception as exc:
        expected = tuple(sorted(EXPECTED_QA_AUTO_SKILLS))
        return SkillDiscoveryReport(
            ok=False,
            plugin_name=plugin_name,
            plugin_version=plugin_version,
            cwd=str(working_directory),
            app_server_executable=None,
            app_server_user_agent=None,
            expected_skills=expected,
            discovered_skills=(),
            missing_skills=expected,
            unexpected_skills=(),
            disabled_skills=(),
            stale_version_skills=(),
            invalid_interface_skills=(),
            skill_paths=(),
            protocol_errors=(),
            findings=(f"Codex App Server skill discovery failed: {type(exc).__name__}",),
        )
    return _build_skill_discovery_report(
        payload,
        cwd=working_directory,
        plugin_name=plugin_name,
        plugin_version=plugin_version,
    )


def _verify_existing_backup(path: Path, expected_digest: str) -> None:
    if not path.exists():
        return
    report = verify_plugin_recovery_archive(path)
    if not report.ok or report.package_digest != expected_digest:
        raise LocalPluginInstallError(
            "BACKUP_CONFLICT",
            "existing plugin backup does not match the exact install scope",
        )


def apply_local_plugin_install(
    plugin_root: Path,
    marketplace_file: Path,
    *,
    preview_id: str,
    scope_digest: str,
    confirmed: bool,
    installer: CodexPluginInstaller | None = None,
    runtime_installer: PluginRuntimeInstaller | None = None,
) -> LocalPluginInstallResult:
    preview = preview_local_plugin_install(plugin_root, marketplace_file)
    if not preview.ok:
        raise LocalPluginInstallError("INSTALL_PREFLIGHT_FAILED", "plugin install preflight failed")
    if not confirmed:
        raise LocalPluginInstallError(
            "AUTHORIZATION_REQUIRED",
            "the exact plugin install scope was not confirmed",
        )
    if preview.preview_id != preview_id or preview.scope_digest != scope_digest:
        raise LocalPluginInstallError(
            "SCOPE_MISMATCH",
            "the plugin source or local marketplace install scope changed",
        )
    assert preview.operation is not None
    assert preview.plugin_name is not None
    assert preview.plugin_version is not None
    assert preview.package_digest is not None
    assert preview.distribution_path is not None
    assert preview.codex_selector is not None
    assert preview.runtime_command is not None

    source = plugin_root.expanduser().resolve()
    target = Path(preview.distribution_path)
    backup = Path(preview.backup_archive) if preview.backup_archive is not None else None
    run_installer = installer or _run_codex_plugin_add
    prepare_runtime = runtime_installer or _install_uv_tool_runtime
    runtime_executable: str

    if source == target:
        runtime_executable = prepare_runtime(target)
        run_installer(preview.codex_selector)
    elif preview.operation == "reinstall":
        runtime_executable = prepare_runtime(target)
        run_installer(preview.codex_selector)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".qa-auto-install-", dir=target.parent) as temp:
            temporary_root = Path(temp)
            staged = temporary_root / "next"
            staged_report = stage_plugin(source, staged)
            if staged_report.package_digest != preview.package_digest:
                raise LocalPluginInstallError(
                    "SCOPE_MISMATCH",
                    "the staged plugin package changed after install preview",
                )
            previous = temporary_root / "previous"
            had_previous = target.exists()
            if had_previous:
                assert preview.current_package_digest is not None
                if backup is None:
                    raise LocalPluginInstallError(
                        "BACKUP_REQUIRED",
                        "an update requires a verified recovery archive",
                    )
                backup.parent.mkdir(parents=True, exist_ok=True)
                _verify_existing_backup(backup, preview.current_package_digest)
                if not backup.exists():
                    build_plugin_recovery_archive(target, backup)
                os.replace(target, previous)
            os.replace(staged, target)
            runtime_prepared = False
            try:
                runtime_executable = prepare_runtime(target)
                runtime_prepared = True
                run_installer(preview.codex_selector)
            except Exception as exc:
                failed = temporary_root / "failed"
                if target.exists():
                    os.replace(target, failed)
                if had_previous:
                    os.replace(previous, target)
                    if runtime_prepared:
                        try:
                            prepare_runtime(target)
                        except Exception:
                            raise LocalPluginInstallError(
                                "MCP_RUNTIME_ROLLBACK_FAILED",
                                "the previous plugin distribution was restored but its "
                                "MCP runtime could not be restored",
                            ) from None
                if isinstance(exc, LocalPluginInstallError):
                    raise
                raise LocalPluginInstallError(
                    "CODEX_PLUGIN_ADD_FAILED",
                    f"Codex plugin install failed and the distribution was restored: "
                    f"{type(exc).__name__}",
                ) from None

    installed = verify_staged_plugin(target)
    if not installed.ok or installed.package_digest != preview.package_digest:
        raise LocalPluginInstallError(
            "INSTALLED_PACKAGE_INVALID",
            "installed plugin distribution failed checksum verification",
        )
    return LocalPluginInstallResult(
        operation=preview.operation,
        plugin_name=preview.plugin_name,
        plugin_version=preview.plugin_version,
        package_digest=preview.package_digest,
        distribution_path=str(target),
        backup_archive=str(backup) if backup is not None else None,
        codex_selector=preview.codex_selector,
        runtime_command=preview.runtime_command,
        runtime_executable=runtime_executable,
    )


def _substitute_plugin_root(value: str, plugin_root: Path) -> str:
    substituted = value.replace("${PLUGIN_ROOT}", str(plugin_root))
    if "${" in substituted:
        raise ValueError("bundled MCP configuration contains an unresolved variable")
    return substituted


def _tree_snapshot(root: Path) -> tuple[tuple[str, str, int], ...]:
    snapshot: list[tuple[str, str, int]] = []
    for path in sorted(
        (candidate for candidate in root.rglob("*") if candidate.is_file()),
        key=lambda candidate: candidate.relative_to(root).as_posix(),
    ):
        content = path.read_bytes()
        snapshot.append(
            (
                path.relative_to(root).as_posix(),
                hashlib.sha256(content).hexdigest(),
                len(content),
            )
        )
    return tuple(snapshot)


async def smoke_plugin_mcp(
    plugin_root: Path,
    workspace_root: Path,
    *,
    timeout_seconds: float = 120,
    command_override: tuple[str, tuple[str, ...]] | None = None,
) -> McpSmokeReport:
    plugin = plugin_root.expanduser().resolve()
    workspace = workspace_root.expanduser().resolve()
    package_before = verify_staged_plugin(plugin)
    findings = list(package_before.findings)
    if not package_before.ok:
        return McpSmokeReport(
            ok=False,
            plugin_name=package_before.plugin_name,
            plugin_version=package_before.plugin_version,
            package_digest=package_before.package_digest,
            tool_count=0,
            required_tools=tuple(sorted(REQUIRED_SMOKE_TOOLS)),
            missing_required_tools=tuple(sorted(REQUIRED_SMOKE_TOOLS)),
            disabled_tools_present=(),
            plugin_root_unchanged=False,
            workspace_root_unchanged=False,
            root_isolation_verified=False,
            findings=tuple(sorted(set(findings))),
        )
    workspace.mkdir(parents=True, exist_ok=True)
    plugin_snapshot = _tree_snapshot(plugin)
    workspace_snapshot = _tree_snapshot(workspace)
    tool_names: set[str] = set()
    root_isolation_verified = False

    try:
        config = _load_object(plugin / ".mcp.json")
        servers = config.get("mcpServers")
        server = servers.get("qa-auto") if isinstance(servers, dict) else None
        if not isinstance(server, dict):
            raise ValueError("bundled qa-auto MCP server configuration is missing")
        command = server.get("command")
        raw_args = server.get("args")
        raw_environment = server.get("env")
        if not isinstance(command, str) or not isinstance(raw_args, list):
            raise ValueError("bundled MCP command or args are invalid")
        if not all(isinstance(item, str) for item in raw_args):
            raise ValueError("bundled MCP args must contain only strings")
        if not isinstance(raw_environment, dict) or not all(
            isinstance(key, str) and isinstance(value, str)
            for key, value in raw_environment.items()
        ):
            raise ValueError("bundled MCP environment must contain only string values")
        args = [_substitute_plugin_root(item, plugin) for item in raw_args]
        if command_override is not None:
            command, override_args = command_override
            args = list(override_args)
        environment = {
            key: value
            for key, value in os.environ.items()
            if key in _SAFE_CHILD_ENVIRONMENT_KEYS and key not in _ROOT_ENVIRONMENT_KEYS
        }
        environment.update(
            {key: _substitute_plugin_root(value, plugin) for key, value in raw_environment.items()}
        )
        # Codex supplies this standard plugin-scoped value when it launches a
        # bundled process. The standalone smoke must reproduce that boundary.
        environment["PLUGIN_ROOT"] = str(plugin)
        parameters = StdioServerParameters(
            command=command,
            args=args,
            env=environment,
            cwd=workspace,
        )
        async with asyncio.timeout(timeout_seconds):
            async with stdio_client(parameters) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    response = await session.list_tools()
                    status = await session.call_tool(
                        "get_workspace_status",
                        {"workspace_root": str(workspace)},
                    )
        tool_names = {tool.name for tool in response.tools}
        status_text = str(status.structuredContent or status.content)
        root_isolation_verified = (
            status.isError is not True
            and str(plugin) in status_text
            and str(workspace) in status_text
            and str(workspace / ".qa-auto") in status_text
        )
        if not root_isolation_verified:
            findings.append("MCP workspace/plugin/state root isolation could not be verified")
    except (OSError, ValueError, json.JSONDecodeError, TimeoutError) as exc:
        findings.append(f"MCP smoke failed: {type(exc).__name__}")

    missing = tuple(sorted(REQUIRED_SMOKE_TOOLS - tool_names))
    disabled = tuple(sorted(DISABLED_SMOKE_TOOLS & tool_names))
    if missing:
        findings.append("MCP smoke is missing required installation tools")
    if disabled:
        findings.append("MCP smoke exposed a capability disabled by the frozen contract")
    package_after = verify_staged_plugin(plugin)
    plugin_unchanged = (
        package_after.ok
        and package_after.package_digest == package_before.package_digest
        and _tree_snapshot(plugin) == plugin_snapshot
    )
    workspace_unchanged = _tree_snapshot(workspace) == workspace_snapshot
    if not plugin_unchanged:
        findings.append("MCP smoke modified the installed plugin package")
    if not workspace_unchanged:
        findings.append("MCP smoke modified the clean workspace")
    return McpSmokeReport(
        ok=not findings,
        plugin_name=package_before.plugin_name,
        plugin_version=package_before.plugin_version,
        package_digest=package_before.package_digest,
        tool_count=len(tool_names),
        required_tools=tuple(sorted(REQUIRED_SMOKE_TOOLS)),
        missing_required_tools=missing,
        disabled_tools_present=disabled,
        plugin_root_unchanged=plugin_unchanged,
        workspace_root_unchanged=workspace_unchanged,
        root_isolation_verified=root_isolation_verified,
        findings=tuple(sorted(set(findings))),
    )
