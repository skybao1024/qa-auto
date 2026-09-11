from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import Awaitable
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from typer.testing import CliRunner

import qa_auto.cli.app as cli_module
from qa_auto.cli.app import app


def run(coro: Awaitable[Any]) -> Any:
    return asyncio.run(coro)


def test_cli_init_and_doctor(tmp_path: Path) -> None:
    runner = CliRunner()

    initialized = runner.invoke(app, ["init", "--project-path", str(tmp_path)])
    diagnosed = runner.invoke(app, ["doctor", "--project-path", str(tmp_path)])

    assert initialized.exit_code == 0, initialized.output
    assert (tmp_path / "qa-auto.yaml").is_file()
    assert (tmp_path / ".qa-auto" / "state.db").is_file()
    assert diagnosed.exit_code == 0, diagnosed.output
    assert '"config": {' in diagnosed.output
    assert '"state": "disconnected"' in diagnosed.output

    help_result = runner.invoke(app, ["--help"])
    assert help_result.exit_code == 0
    for command in (
        "package-check",
        "package-plugin",
        "verify-plugin-package",
        "plan-run",
        "run",
        "get-test-run",
        "cancel-run",
        "list-regression-bugs",
        "plan-regression",
        "regress",
        "preview-defects",
        "record-defects",
    ):
        assert command in help_result.output


def test_cli_builds_and_recovers_plugin_without_remote_access(tmp_path: Path) -> None:
    runner = CliRunner()
    root = Path(__file__).resolve().parents[2]
    output = tmp_path / "dist"

    checked = runner.invoke(app, ["package-check", "--plugin-root", str(root)])
    packaged = runner.invoke(
        app,
        [
            "package-plugin",
            "--plugin-root",
            str(root),
            "--output-dir",
            str(output),
        ],
    )

    assert checked.exit_code == 0, checked.output
    assert '"pingcode_network_requests": 0' in checked.output
    assert '"pingcode_writes": 0' in checked.output
    assert packaged.exit_code == 0, packaged.output
    staged = output / "qa-auto"
    archives = list(output.glob("qa-auto-plugin-*.zip"))
    assert staged.is_dir()
    assert len(archives) == 1

    for artifact in (staged, archives[0]):
        verified = runner.invoke(app, ["verify-plugin-package", str(artifact)])
        assert verified.exit_code == 0, verified.output
        assert '"ok": true' in verified.output
        assert '"pingcode_writes": 0' in verified.output


def test_cli_connect_hides_secret_and_has_no_secret_option(
    tmp_path: Path, monkeypatch: Any
) -> None:
    runner = CliRunner()
    captured: dict[str, str] = {}

    async def fake_connect(root: Path, client_id: str, client_secret: Any) -> None:
        captured["root"] = str(root)
        captured["client_id"] = client_id
        captured["client_secret"] = client_secret.get_secret_value()

    monkeypatch.setattr(cli_module, "_connect", fake_connect)

    result = runner.invoke(
        app,
        ["connect", "--client-id", "client-id", "--project-path", str(tmp_path)],
        input="client-secret-value\n",
    )
    help_result = runner.invoke(app, ["connect", "--help"])

    assert result.exit_code == 0, result.output
    assert captured == {
        "root": str(tmp_path),
        "client_id": "client-id",
        "client_secret": "client-secret-value",
    }
    assert "client-secret-value" not in result.output
    assert "--client-secret" not in help_result.output


def test_local_mcp_stdio_advertises_read_only_tools(tmp_path: Path) -> None:
    async def inspect() -> None:
        environment = dict(os.environ)
        environment["QA_AUTO_PROJECT_ROOT"] = str(tmp_path)
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-m", "qa_auto.mcp.server"],
            env=environment,
        )
        async with stdio_client(parameters) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                response = await session.list_tools()
                blocked_preview = await session.call_tool("preview_case_sync", {})

        tools = {tool.name: tool for tool in response.tools}
        read_only_tools = {
            "get_connection_status",
            "get_test_run",
            "get_work_item_context",
            "discover_pingcode_bug_schema",
            "list_regression_bug_candidates",
            "list_test_contexts",
            "preview_case_sync",
            "preview_defect_drafts",
            "preview_pingcode_bug_submission",
            "preview_regression_scope",
            "preview_test_run",
        }
        remote_read_tools = {
            "discover_pingcode_bug_schema",
            "get_work_item_context",
            "list_test_contexts",
            "preview_case_sync",
            "preview_pingcode_bug_submission",
        }
        execution_tools = {
            "run_test_automation",
            "cancel_test_run",
            "run_bug_regression",
        }
        pingcode_write_tools = {"create_pingcode_bugs_from_run"}
        local_write_tools = {"record_defect_drafts"}
        legacy_tools = (
            read_only_tools
            | execution_tools
            | pingcode_write_tools
            | local_write_tools
        )
        catalog_path = (
            Path(__file__).resolve().parents[2]
            / "contracts"
            / "qa-auto-v2"
            / "mcp-tools.json"
        )
        catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
        v2_tools = {
            item["name"]
            for item in catalog["tools"]
            if item["implementation_phase"] <= 6
        }
        assert legacy_tools | v2_tools <= set(tools)
        for name in read_only_tools:
            tool = tools[name]
            assert tool.annotations is not None
            assert tool.annotations.readOnlyHint is True
            assert tool.annotations.destructiveHint is False
            assert tool.annotations.openWorldHint is (name in remote_read_tools)
        for name in execution_tools:
            tool = tools[name]
            assert tool.annotations is not None
            assert tool.annotations.readOnlyHint is False
            assert tool.annotations.destructiveHint is True
            assert tool.annotations.openWorldHint is False
        for name in pingcode_write_tools:
            tool = tools[name]
            assert tool.annotations is not None
            assert tool.annotations.readOnlyHint is False
            assert tool.annotations.destructiveHint is False
            assert tool.annotations.openWorldHint is True
        for name in local_write_tools:
            tool = tools[name]
            assert tool.annotations is not None
            assert tool.annotations.readOnlyHint is False
            assert tool.annotations.destructiveHint is False
            assert tool.annotations.openWorldHint is False
        assert blocked_preview.isError is not True
        assert "QA_AUTO_CONFIG_NOT_FOUND" in str(blocked_preview.content)
        assert "apply_case_sync" not in tools

    run(inspect())
