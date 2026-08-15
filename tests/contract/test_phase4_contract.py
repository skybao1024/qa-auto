from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from qa_auto.regression.models import RegressionEvidence

ROOT = Path(__file__).resolve().parents[2]


def test_phase4_contract_keeps_every_pingcode_write_unavailable_or_disabled() -> None:
    payload = json.loads(
        (ROOT / "contracts" / "pingcode" / "phase4-contract.json").read_text(
            encoding="utf-8"
        )
    )

    assert payload["status"] == "local_mock_contract_only"
    assert payload["project_boundary"]["configured_project"] == "PUL / PulseBox"
    assert payload["project_boundary"]["testhub_visible_libraries"] == 0
    assert payload["project_boundary"]["test_library_id_configured"] is False
    writes = payload["remote_write_operations"]
    assert writes["network_requests_allowed"] is False
    assert set(writes.values()) <= {"unavailable", "disabled", False}
    serialized = json.dumps(payload).casefold()
    assert "client_secret" not in serialized
    assert "bearer " not in serialized


def test_regression_evidence_contract_rejects_path_traversal_and_extra_fields() -> None:
    with pytest.raises(ValidationError, match="safe and relative"):
        RegressionEvidence(
            relative_path="../outside/report.html",
            checksum_sha256="a" * 64,
            size_bytes=10,
        )
    with pytest.raises(ValidationError, match="Extra inputs"):
        RegressionEvidence(
            relative_path=".qa-auto/runs/run-safe/report.html",
            checksum_sha256="a" * 64,
            size_bytes=10,
            authorization="Bearer forbidden",
        )
