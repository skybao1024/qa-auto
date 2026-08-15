from pathlib import Path

import pytest
import yaml

from qa_auto.config import (
    RegressionProfileConfig,
    default_config,
    load_config,
    write_config,
)


def test_default_config_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "qa-auto.yaml"
    write_config(path, default_config("sample"))

    config = load_config(path)

    assert config.project.name == "sample"
    assert [item.type for item in config.frameworks] == ["pytest", "playwright"]
    assert "access_token" not in path.read_text()


@pytest.mark.parametrize(
    "key", ["token", "access-token", "refresh_token", "client_secret", "password"]
)
def test_config_rejects_secret_like_keys(tmp_path: Path, key: str) -> None:
    path = tmp_path / "qa-auto.yaml"
    payload = default_config("sample").model_dump(mode="json")
    payload["pingcode"][key] = "forbidden"
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")

    with pytest.raises(ValueError, match="secret-like config key"):
        load_config(path)


def test_config_rejects_multiline_runner_command(tmp_path: Path) -> None:
    path = tmp_path / "qa-auto.yaml"
    payload = default_config("sample").model_dump(mode="json")
    payload["frameworks"][0]["command"] = "pytest\necho unsafe"
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")

    with pytest.raises(ValueError, match="single line"):
        load_config(path)


def test_regression_profile_requires_an_existing_runner_selection(tmp_path: Path) -> None:
    path = tmp_path / "qa-auto.yaml"
    config = default_config("sample")
    config.regression.profiles["bug-profile"] = RegressionProfileConfig(
        framework="pytest",
        selection="missing",
        local_case_ids=["case-login-0001"],
    )
    write_config(path, config)

    with pytest.raises(ValueError, match="missing runner selection"):
        load_config(path)
