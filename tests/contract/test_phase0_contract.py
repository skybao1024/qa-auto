import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = ROOT / "contracts" / "pingcode" / "phase0-contract.json"


def test_phase0_contract_covers_required_domains() -> None:
    payload = json.loads(CONTRACT.read_text(encoding="utf-8"))
    operations = {item["id"]: item for item in payload["operations"]}

    assert payload["base_url"] == "https://open.pingcode.com"
    assert operations["client_credentials_issue"]["method"] == "GET"
    assert operations["client_credentials_issue"]["documented_request"]["query"] == [
        "grant_type=client_credentials",
        "client_id",
        "client_secret",
    ]
    assert operations["create_test_case"]["method"] == "POST"
    assert operations["list_test_cases"]["method"] == "GET"
    assert operations["list_test_cases"]["path"] == "/v1/testhub/cases"
    assert operations["create_test_plan"]["method"] == "POST"
    assert operations["create_test_run"]["method"] == "POST"
    assert operations["update_test_run"]["method"] == "PATCH"
    assert operations["search_work_items"]["method"] == "POST"
    assert operations["search_work_items"]["path"] == "/v1/pjm/work_items/search"
    assert operations["search_work_items"]["live_validation"]["result"] == "pass-read-only"
    assert operations["get_work_item"]["method"] == "GET"
    assert operations["create_work_item"]["method"] == "POST"
    assert operations["upload_attachment"]["content_type"] == "multipart/form-data"
    assert operations["client_credentials_invalidate"]["method"] is None
    assert operations["create_relation"]["method"] is None


def test_phase0_spike_contract_check_is_executable() -> None:
    result = subprocess.run(
        [sys.executable, "spikes/pingcode_phase0.py", "check-contract"],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert '"result": "pass"' in result.stdout
    assert "access_token" not in result.stdout


def test_live_write_requires_two_explicit_gates() -> None:
    result = subprocess.run(
        [sys.executable, "spikes/pingcode_phase0.py", "live-write"],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 2
    assert "PINGCODE_ACCESS_TOKEN" in result.stderr
    assert "--client-id" in result.stderr
