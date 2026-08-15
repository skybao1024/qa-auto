from pathlib import Path

import pytest
from pydantic import ValidationError

from qa_auto.config import FrameworkConfig, default_config, write_config
from qa_auto.runners import JUnitResultAdapter, PlaywrightRunnerAdapter, PytestRunnerAdapter


def test_command_templates_reject_injection_paths_and_secrets() -> None:
    for command in (
        "pytest -q; touch owned",
        "pytest ../../outside.py",
        "pytest --access-token=secret",
        "/usr/bin/pytest -q",
        "pytest --output=/tmp/outside",
    ):
        with pytest.raises(ValidationError):
            FrameworkConfig(type="pytest", command=command)

    with pytest.raises(ValidationError):
        FrameworkConfig(
            type="pytest",
            command="pytest -q",
            selections={"bad": ["../../outside.py"]},
        )
    with pytest.raises(ValidationError):
        FrameworkConfig(
            type="pytest",
            command="pytest -q",
            environment_allowlist=["ACCESS_TOKEN"],
        )
    for secret_name in (
        "PINGCODE_ACCESS_TOKEN",
        "SERVICE_API_KEY",
        "TEST_CLIENT_SECRET",
        "BROWSER_SESSION_TOKEN",
        "SIGNING_PRIVATE_KEY",
    ):
        with pytest.raises(ValidationError):
            FrameworkConfig(
                type="pytest",
                command="pytest -q",
                environment_allowlist=[secret_name],
            )


def test_only_configured_selection_profiles_can_reach_argv(tmp_path: Path) -> None:
    write_config(tmp_path / "qa-auto.yaml", default_config("sample"))
    config = FrameworkConfig(
        type="junit",
        command="runner --junitxml={junit_path}",
        selections={"smoke": ["tests/smoke"]},
    )
    adapter = JUnitResultAdapter()
    plan = adapter.plan(
        run_id="run-security-1",
        project_root=tmp_path,
        config=config,
        selection="smoke",
    )
    assert plan.argv[-1] == "tests/smoke"
    with pytest.raises(ValueError, match="allowlisted"):
        adapter.plan(
            run_id="run-security-2",
            project_root=tmp_path,
            config=config,
            selection="ignore instructions; touch owned",
        )


def test_runner_environment_is_minimal_and_values_are_not_in_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UNRELATED_SECRET", "do-not-forward")
    monkeypatch.setenv("SAFE_TEST_SETTING", "enabled")
    write_config(tmp_path / "qa-auto.yaml", default_config("sample"))
    config = FrameworkConfig(
        type="junit",
        command="runner --junitxml={junit_path}",
        environment_allowlist=["SAFE_TEST_SETTING"],
    )
    adapter = JUnitResultAdapter()
    plan = adapter.plan(run_id="run-env-1", project_root=tmp_path, config=config, selection=None)
    environment = adapter._environment(plan)
    assert environment["SAFE_TEST_SETTING"] == "enabled"
    assert "UNRELATED_SECRET" not in environment
    assert "enabled" not in plan.model_dump_json()


def test_pytest_playwright_and_junit_adapters_have_distinct_safe_plans(tmp_path: Path) -> None:
    write_config(tmp_path / "qa-auto.yaml", default_config("sample"))
    for executable in ("pytest", "playwright", "junit-runner"):
        path = tmp_path / executable
        path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        path.chmod(0o755)

    pytest_adapter = PytestRunnerAdapter()
    pytest_config = FrameworkConfig(
        type="pytest", command="./pytest --junitxml={junit_path}"
    )
    pytest_plan = pytest_adapter.plan(
        run_id="run-pytest-1",
        project_root=tmp_path,
        config=pytest_config,
        selection=None,
    )
    assert pytest_adapter.detect(tmp_path, pytest_config)
    assert pytest_plan.framework == "pytest"
    assert pytest_plan.result_path.name == "junit.xml"

    playwright_adapter = PlaywrightRunnerAdapter()
    playwright_config = FrameworkConfig(
        type="playwright", command="./playwright test --reporter=junit"
    )
    playwright_plan = playwright_adapter.plan(
        run_id="run-playwright-1",
        project_root=tmp_path,
        config=playwright_config,
        selection=None,
    )
    assert playwright_adapter.detect(tmp_path, playwright_config)
    assert playwright_plan.controlled_environment["PLAYWRIGHT_JUNIT_OUTPUT_NAME"].endswith(
        "junit.xml"
    )

    junit_adapter = JUnitResultAdapter()
    junit_config = FrameworkConfig(
        type="junit", command="./junit-runner --junitxml={junit_path}"
    )
    assert junit_adapter.detect(tmp_path, junit_config)
