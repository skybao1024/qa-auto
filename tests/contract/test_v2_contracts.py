from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
import yaml
from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import ValidationError

ROOT = Path(__file__).resolve().parents[2]
CONTRACT_ROOT = ROOT / "contracts" / "qa-auto-v2"
VALID_ROOT = CONTRACT_ROOT / "examples" / "valid"
INVALID_ROOT = CONTRACT_ROOT / "examples" / "invalid"
SCHEMA_PATHS = {
    "config": CONTRACT_ROOT / "config.schema.json",
    "case": CONTRACT_ROOT / "case.schema.json",
    "web": CONTRACT_ROOT / "web.schema.json",
    "api": CONTRACT_ROOT / "api.schema.json",
}
ADR_PATHS = sorted((ROOT / "docs" / "adr").glob("*.md"))
ALLOWED_EFFECTS = {
    "read",
    "local_write",
    "browser_read",
    "browser_mutation",
    "external_write",
}
MUTATING_EFFECTS = {"local_write", "browser_mutation", "external_write"}
SCALAR_EXTENSION_MAPS = [
    (("pingcode", "field_mappings"), "field-example"),
    (("secrets", "browser_auth_aliases"), "example-alias"),
]
FORBIDDEN_SECRET_PROPERTY_NAMES = [
    "client_secret",
    "client-secret",
    "ClientSecret",
    "pingcodeClientSecret",
    "pingcodecLiEnTsEcReT",
    "api_key",
    "API-KEY",
    "ApiKey",
    "myApiKey",
    "auth_token",
    "authToken",
    "refreshToken",
    "accessToken",
    "token",
    "myToken",
    "myAuThToKeN",
    "password",
    "myPassword",
    "secret",
    "mySecret",
]
ALLOWED_SCALAR_EXTENSION_PROPERTY_NAMES = [
    "severity",
    "browser",
    "story_points",
    "password_policy",
    "token_type",
]


def load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def validator_for(kind: str) -> Draft202012Validator:
    return Draft202012Validator(load_json(SCHEMA_PATHS[kind]), format_checker=FormatChecker())


def validation_issues(kind: str, payload: dict[str, Any]) -> list[ValidationError]:
    return sorted(
        validator_for(kind).iter_errors(payload),
        key=lambda item: [str(part) for part in item.absolute_path],
    )


def validation_errors(kind: str, payload: dict[str, Any]) -> list[str]:
    return [error.message for error in validation_issues(kind, payload)]


def flatten_validation_issues(issues: list[ValidationError]) -> list[ValidationError]:
    flattened: list[ValidationError] = []
    remaining = list(issues)
    while remaining:
        issue = remaining.pop(0)
        flattened.append(issue)
        remaining[0:0] = issue.context
    return flattened


def action_constants(schema: dict[str, Any]) -> set[str]:
    result: set[str] = set()

    def visit(value: object) -> None:
        if isinstance(value, dict):
            action = value.get("properties", {}).get("action")
            if isinstance(action, dict) and isinstance(action.get("const"), str):
                result.add(action["const"])
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(schema)
    return result


def assert_catalog_invariants(catalog: dict[str, Any]) -> None:
    assert catalog["schema"] == "qa-auto.mcp-tools/v2"
    assert catalog["version"] == 2
    assert catalog["status"] == "target_v2_contract"
    assert set(catalog["effect_classes"]) == ALLOWED_EFFECTS
    tools = catalog["tools"]
    names = [tool["name"] for tool in tools]
    assert len(names) == len(set(names))
    by_name = {tool["name"]: tool for tool in tools}

    for tool in tools:
        assert tool["stability"] == "target_v2_contract"
        assert 1 <= tool["implementation_phase"] <= 7
        assert tool["effect"] in ALLOWED_EFFECTS
        assert tool["confirmation"] in catalog["confirmation_modes"]
        assert tool["input"]["responsibility"]
        assert isinstance(tool["input"]["required_fields"], list)
        assert isinstance(tool["input"]["optional_fields"], list)
        assert tool["output"]["responsibility"]
        assert tool["output"]["stable_fields"]
        assert tool["errors"] and len(tool["errors"]) == len(set(tool["errors"]))

        if tool["effect"] in MUTATING_EFFECTS:
            assert tool["confirmation"] == "exact_scope"
            assert tool["scope_digest_required"] is True
            assert {"preview_id", "scope_digest", "confirmed"} <= set(
                tool["input"]["required_fields"]
            )
            partner = tool["preview_partner"]
            assert isinstance(partner, str) and partner in by_name
            assert by_name[partner]["effect"] == "read"
        else:
            assert tool["confirmation"] == "none"
            assert tool["preview_partner"] is None
            assert tool["scope_digest_required"] is False


def test_exactly_four_draft_2020_12_schemas_are_valid() -> None:
    paths = sorted(CONTRACT_ROOT.glob("*.schema.json"))
    assert paths == sorted(SCHEMA_PATHS.values())
    ids: set[str] = set()
    for path in paths:
        schema = load_json(path)
        Draft202012Validator.check_schema(schema)
        assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
        ids.add(schema["$id"])
    assert len(ids) == 4


@pytest.mark.parametrize(
    ("kind", "filename"),
    [
        ("config", "config-minimal.json"),
        ("config", "config-full.json"),
        ("case", "case-minimal.json"),
        ("case", "case-full.json"),
        ("web", "web-minimal.json"),
        ("web", "web-full.json"),
        ("api", "api-minimal.json"),
        ("api", "api-full.json"),
    ],
)
def test_minimal_and_full_examples_validate(kind: str, filename: str) -> None:
    payload = load_json(VALID_ROOT / filename)
    assert validation_errors(kind, payload) == []


def test_multiple_environments_have_exact_origins_and_fixed_codex_browser() -> None:
    payload = load_json(VALID_ROOT / "config-full.json")
    environments = payload["web"]["environments"]
    assert set(environments) == {"local", "staging"}
    assert payload["web"]["browser"]["surface"] == "codex_in_app_browser"

    for environment in environments.values():
        base = urlsplit(environment["base_url"])
        base_origin = f"{base.scheme}://{base.hostname}:{base.port}"
        assert base.port is not None
        assert base_origin in environment["allowed_origins"]
        for raw_origin in environment["allowed_origins"]:
            origin = urlsplit(raw_origin)
            assert origin.scheme in {"http", "https"}
            assert origin.hostname and origin.port is not None
            assert origin.path == "" and not origin.query and not origin.fragment


@pytest.mark.parametrize(
    "filename",
    [
        "config-v1.json",
        "config-api-key.json",
        "config-client-secret.json",
        "config-token.json",
        "config-field-mapping-client-secret.json",
        "config-field-mapping-api-key.json",
        "config-field-mapping-token.json",
        "config-field-mapping-password.json",
        "config-absolute-path.json",
        "config-traversal-path.json",
        "config-external-browser.json",
        "config-origin-without-port.json",
    ],
)
def test_invalid_config_fixtures_fail(filename: str) -> None:
    errors = validation_errors("config", load_json(INVALID_ROOT / filename))
    assert errors, filename


@pytest.mark.parametrize(
    "filename",
    [
        "case-unknown-state.json",
        "case-unknown-risk.json",
        "case-missing-source-trace.json",
        "case-missing-expected-result.json",
        "case-absolute-automation-path.json",
        "case-traversal-automation-path.json",
    ],
)
def test_invalid_case_fixtures_fail(filename: str) -> None:
    errors = validation_errors("case", load_json(INVALID_ROOT / filename))
    assert errors, filename


@pytest.mark.parametrize(
    "filename",
    [
        "web-evaluate.json",
        "web-javascript.json",
        "web-shell.json",
        "web-dynamic-import.json",
        "web-unknown-action.json",
    ],
)
def test_arbitrary_code_and_unknown_action_fixtures_fail(filename: str) -> None:
    payload = load_json(INVALID_ROOT / filename)
    assert validation_errors("web", payload), filename
    allowed = action_constants(load_json(SCHEMA_PATHS["web"]))
    assert payload["steps"][0]["action"] not in allowed


@pytest.mark.parametrize("filename", ["api-authorization.json", "api-external-url.json"])
def test_unsafe_api_fixtures_fail(filename: str) -> None:
    assert validation_errors("api", load_json(INVALID_ROOT / filename)), filename


def test_inline_password_fixture_fails_only_for_forbidden_property() -> None:
    payload = load_json(INVALID_ROOT / "web-inline-password.json")
    issues = flatten_validation_issues(validation_issues("web", payload))
    assert any(
        list(issue.absolute_path) == ["steps", 0]
        and issue.validator == "unevaluatedProperties"
        and issue.message
        == "Unevaluated properties are not allowed ('password' was unexpected)"
        for issue in issues
    )

    repaired = deepcopy(payload)
    repaired["steps"][0].pop("password")
    assert validation_errors("web", repaired) == []


def test_secret_fields_are_structurally_rejected() -> None:
    expected_fields = {
        "config-api-key.json": ("api_key", []),
        "config-client-secret.json": ("client_secret", ["pingcode"]),
        "config-token.json": ("token", ["secrets"]),
    }
    for filename, (field, expected_path) in expected_fields.items():
        payload = load_json(INVALID_ROOT / filename)
        issues = validation_issues("config", payload)
        assert len(issues) == 1
        assert list(issues[0].absolute_path) == expected_path
        assert issues[0].validator == "additionalProperties"
        assert f"'{field}' was unexpected" in issues[0].message

        repaired = deepcopy(payload)
        target: dict[str, Any] = repaired
        for part in expected_path:
            target = target[part]
        target.pop(field)
        assert validation_errors("config", repaired) == []


@pytest.mark.parametrize(
    ("filename", "field"),
    [
        ("config-field-mapping-client-secret.json", "client_secret"),
        ("config-field-mapping-api-key.json", "api_key"),
        ("config-field-mapping-token.json", "token"),
        ("config-field-mapping-password.json", "password"),
    ],
)
def test_field_mapping_secret_names_fail_at_property_name_and_recover(
    filename: str,
    field: str,
) -> None:
    payload = load_json(INVALID_ROOT / filename)
    issues = validation_issues("config", payload)
    assert len(issues) == 1
    assert list(issues[0].absolute_path) == ["pingcode", "field_mappings"]
    assert issues[0].validator == "not"
    assert f"'{field}' should not be valid" in issues[0].message

    repaired = deepcopy(payload)
    repaired["pingcode"]["field_mappings"].pop(field)
    assert validation_errors("config", repaired) == []


@pytest.mark.parametrize(
    ("map_path", "map_value"),
    SCALAR_EXTENSION_MAPS,
    ids=["pingcode-field-mappings", "browser-auth-aliases"],
)
@pytest.mark.parametrize("field", FORBIDDEN_SECRET_PROPERTY_NAMES)
def test_scalar_extension_maps_reject_secret_name_variants_and_recover(
    map_path: tuple[str, ...],
    map_value: str,
    field: str,
) -> None:
    payload = load_json(VALID_ROOT / "config-full.json")
    assert validation_errors("config", payload) == []

    target: dict[str, Any] = payload
    for part in map_path:
        target = target[part]
    target[field] = map_value

    issues = validation_issues("config", payload)
    assert len(issues) == 1
    assert list(issues[0].absolute_path) == list(map_path)
    assert issues[0].validator == "not"
    assert f"'{field}' should not be valid" in issues[0].message

    target.pop(field)
    assert validation_errors("config", payload) == []


@pytest.mark.parametrize(
    ("map_path", "map_value"),
    SCALAR_EXTENSION_MAPS,
    ids=["pingcode-field-mappings", "browser-auth-aliases"],
)
@pytest.mark.parametrize("field", ALLOWED_SCALAR_EXTENSION_PROPERTY_NAMES)
def test_scalar_extension_maps_allow_non_secret_descriptive_names(
    map_path: tuple[str, ...],
    map_value: str,
    field: str,
) -> None:
    payload = load_json(VALID_ROOT / "config-full.json")
    target: dict[str, Any] = payload
    for part in map_path:
        target = target[part]
    target[field] = map_value

    assert validation_errors("config", payload) == []


def test_unsafe_asset_paths_are_rejected_for_intended_fields() -> None:
    config_absolute = load_json(INVALID_ROOT / "config-absolute-path.json")
    config_traversal = load_json(INVALID_ROOT / "config-traversal-path.json")
    case_absolute = load_json(INVALID_ROOT / "case-absolute-automation-path.json")
    case_traversal = load_json(INVALID_ROOT / "case-traversal-automation-path.json")
    assert config_absolute["workspace"]["public_root"].startswith("/")
    assert ".." in config_traversal["workspace"]["cases_dir"]
    assert case_absolute["automation_ref"].startswith("/")
    assert ".." in case_traversal["automation_ref"]
    assert validation_errors("config", config_absolute)
    assert validation_errors("config", config_traversal)
    assert validation_errors("case", case_absolute)
    assert validation_errors("case", case_traversal)


def test_case_lifecycle_trace_and_expectation_errors_are_specific() -> None:
    state_errors = validation_errors("case", load_json(INVALID_ROOT / "case-unknown-state.json"))
    risk_errors = validation_errors("case", load_json(INVALID_ROOT / "case-unknown-risk.json"))
    source_errors = validation_errors(
        "case", load_json(INVALID_ROOT / "case-missing-source-trace.json")
    )
    expected_errors = validation_errors(
        "case", load_json(INVALID_ROOT / "case-missing-expected-result.json")
    )
    assert any("reviewed" in error and "not one of" in error for error in state_errors)
    assert any("critical" in error and "not one of" in error for error in risk_errors)
    assert any("non-empty" in error for error in source_errors)
    assert any("expected_result" in error and "required" in error for error in expected_errors)


def test_v1_input_is_not_silently_accepted_as_v2() -> None:
    legacy_yaml = yaml.safe_load((ROOT / "qa-auto.yaml").read_text(encoding="utf-8"))
    fixture = load_json(INVALID_ROOT / "config-v1.json")
    assert legacy_yaml["version"] == 1 and fixture["version"] == 1
    assert validation_errors("config", legacy_yaml)
    assert any("2 was expected" in error for error in validation_errors("config", fixture))


def test_schemas_have_no_unrestricted_additional_properties_escape_hatch() -> None:
    for path in SCHEMA_PATHS.values():
        schema = load_json(path)

        def visit(value: object) -> None:
            if isinstance(value, dict):
                assert value.get("additionalProperties") is not True
                for child in value.values():
                    visit(child)
            elif isinstance(value, list):
                for child in value:
                    visit(child)

        visit(schema)


def test_web_action_vocabulary_is_closed_and_complete() -> None:
    schema = load_json(SCHEMA_PATHS["web"])
    assert action_constants(schema) == {
        "navigate",
        "click",
        "fill",
        "select",
        "check",
        "uncheck",
        "press",
        "wait_for",
        "expect_visible",
        "expect_hidden",
        "expect_text",
        "expect_value",
        "expect_url",
        "screenshot",
    }


def test_mcp_catalog_has_unique_complete_effect_contracts() -> None:
    catalog = load_json(CONTRACT_ROOT / "mcp-tools.json")
    assert_catalog_invariants(catalog)
    assert catalog["disabled_capabilities"] == [
        "pingcode_testhub_apply",
        "pingcode_bug_status_publication",
        "pingcode_arbitrary_attachment_upload",
    ]
    assert "does not assert" in catalog["contract_note"]


@pytest.mark.parametrize(
    ("field", "invalid_value"),
    [
        ("preview_partner", None),
        ("confirmation", "none"),
        ("scope_digest_required", False),
    ],
)
def test_external_write_cannot_omit_preview_confirmation_or_digest(
    field: str,
    invalid_value: object,
) -> None:
    catalog = load_json(CONTRACT_ROOT / "mcp-tools.json")
    broken = deepcopy(catalog)
    external = next(tool for tool in broken["tools"] if tool["effect"] == "external_write")
    external[field] = invalid_value
    with pytest.raises(AssertionError):
        assert_catalog_invariants(broken)


def test_material_documents_agree_on_v2_boundaries() -> None:
    prd = (ROOT / "docs" / "qa-auto-v2-prd.md").read_text(encoding="utf-8")
    plan = (ROOT / "docs" / "development-plan.md").read_text(encoding="utf-8")
    tools = (ROOT / "docs" / "contracts" / "mcp-tools-v2.md").read_text(encoding="utf-8")
    adrs = "\n".join(path.read_text(encoding="utf-8") for path in ADR_PATHS)
    combined = "\n".join((prd, plan, tools, adrs))

    assert "Web/API" in plan and "浏览器 Web 与同源 REST API" in prd
    assert all("Codex App Browser" in text for text in (prd, plan, tools, adrs))
    assert "不包含、下载或启动独立浏览器" in prd
    assert "qa-tests/" in prd and "runs/<run-id>/" in prd
    assert all("qa-tests/runs" in text for text in (plan, tools, adrs))
    assert ".qa-auto/runs/" in plan and "v1" in plan
    assert "TestHub" in combined and "Bug 状态" in combined
    assert "TestHub apply" in plan and "disabled" in plan
    assert "Bug status publication" in plan and "禁用" in plan
    assert "任意 JavaScript" in combined and "Shell" in combined
    assert "静默" in adrs and "未经授权" in adrs


def test_new_adrs_are_accepted_and_complete() -> None:
    assert {path.name[:4] for path in ADR_PATHS}.issuperset({"0014", "0015"})
    for path in ADR_PATHS:
        text = path.read_text(encoding="utf-8")
        assert "状态" in text and "Accepted" in text
        for section in ("## 背景", "## 决策", "## 备选方案", "## 后果"):
            assert section in text, path
