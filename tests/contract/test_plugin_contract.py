import json
import tomllib
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def test_plugin_manifest_and_companion_paths_exist() -> None:
    manifest = json.loads((ROOT / ".codex-plugin" / "plugin.json").read_text())
    mcp = json.loads((ROOT / ".mcp.json").read_text())

    assert manifest["name"] == "qa-auto"
    assert manifest["skills"] == "./skills/"
    assert manifest["mcpServers"] == "./.mcp.json"
    assert "qa-auto" in mcp["mcpServers"]
    assert "apps" not in manifest
    assert "hooks" not in manifest
    assert manifest["version"].startswith("0.1.0+codex.")


def test_plugin_uses_local_client_credentials_without_broker_entrypoint() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    scripts = project["project"]["scripts"]
    dependencies = project["project"]["dependencies"]

    assert "qa-auto-broker" not in scripts
    assert not list((ROOT / "src" / "qa_auto" / "broker").glob("*.py"))
    assert all(not item.startswith(("fastapi", "uvicorn")) for item in dependencies)


def test_skills_have_valid_frontmatter_and_no_secret_instructions() -> None:
    skill_files = sorted((ROOT / "skills").glob("*/SKILL.md"))
    assert len(skill_files) == 3
    for path in skill_files:
        text = path.read_text(encoding="utf-8")
        _, frontmatter, body = text.split("---", 2)
        metadata = yaml.safe_load(frontmatter)
        assert metadata["name"] == path.parent.name
        assert metadata["description"]
        assert "client_secret=" not in body
        agent_metadata = yaml.safe_load(
            (path.parent / "agents" / "openai.yaml").read_text(encoding="utf-8")
        )
        interface = agent_metadata["interface"]
        assert 25 <= len(interface["short_description"]) <= 64
        assert f"${path.parent.name}" in interface["default_prompt"]


def test_generation_skill_matches_available_safe_tool_boundary() -> None:
    text = (ROOT / "skills" / "generate-test-cases" / "SKILL.md").read_text(encoding="utf-8")

    assert "preview_case_sync" in text
    assert "apply_case_sync" in text
    assert "disabled" in text.casefold()


def test_run_skill_matches_preview_confirmation_and_read_only_tool_boundary() -> None:
    text = (ROOT / "skills" / "run-automation" / "SKILL.md").read_text(encoding="utf-8")

    for name in (
        "preview_test_run",
        "run_test_automation",
        "get_test_run",
        "cancel_test_run",
    ):
        assert name in text
    assert "confirmed_scope_id" in text
    assert "PingCode" in text and "disabled" in text.casefold()
    assert "preview_defect_drafts" in text
    assert "record_defect_drafts" in text
    assert "create_defect_from_failure" in text and "unavailable" in text.casefold()


def test_regression_skill_matches_exact_profile_and_disabled_remote_boundary() -> None:
    text = (ROOT / "skills" / "regress-pingcode-defect" / "SKILL.md").read_text(
        encoding="utf-8"
    )

    for name in (
        "list_regression_bug_candidates",
        "get_work_item_context",
        "preview_regression_scope",
        "run_bug_regression",
        "get_test_run",
    ):
        assert name in text
    assert "confirmed_scope_id" in text
    assert "profile" in text
    assert "publish_regression_outcome" in text and "unavailable" in text.casefold()


def test_local_ai_evaluation_fixtures_parse() -> None:
    fixtures = sorted((ROOT / "evals").glob("*.yaml"))
    assert {path.name for path in fixtures} == {
        "generate-test-cases-v1.yaml",
        "regress-pingcode-defect-v1.yaml",
        "security-hardening-v1.yaml",
    }
    for path in fixtures:
        payload = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert payload["version"] == 1
        assert payload["status"] == "local-evaluation-fixtures"
        assert payload["scenarios"]


def test_phase5_contract_keeps_distribution_local_and_pingcode_writes_zero() -> None:
    payload = json.loads(
        (ROOT / "contracts" / "plugin" / "phase5-contract.json").read_text(
            encoding="utf-8"
        )
    )

    assert payload["phase"] == 5
    assert payload["plugin"]["skills"] == 3
    assert payload["package"]["safe_restore"] is True
    assert payload["security"]["live_write_tools_registered"] is False
    assert payload["pingcode_boundary"]["configured_project"] == "PUL / PulseBox only"
    assert payload["pingcode_boundary"]["testhub_visible_libraries"] == 0
    assert payload["pingcode_boundary"]["test_library_id_configured"] is False
    assert payload["pingcode_boundary"]["writes"] == 0
    assert payload["distribution"]["marketplace_points_to_current_source"] is False
    assert payload["distribution"]["reinstall_performed"] is False
