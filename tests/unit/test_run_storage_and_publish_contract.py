from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from qa_auto.domain.runs import CaseResult, CaseStatus, RunnerInfo, RunStatus
from qa_auto.domain.runs import TestRun as RunModel
from qa_auto.pingcode.run_publish import AttachmentContract, RunPublishEnvelope
from qa_auto.storage.database import Database


def finished_run(run_id: str = "run-storage-0001") -> RunModel:
    queued = RunModel(
        run_id=run_id,
        project_id="sample",
        runner=RunnerInfo(framework="junit", command_summary=("runner",)),
    )
    running = queued.transition(RunStatus.RUNNING, at=datetime(2026, 8, 15, tzinfo=UTC))
    return running.with_results(
        status=RunStatus.PASSED,
        case_results=(CaseResult(local_case_id="case-1", name="works", status=CaseStatus.PASSED),),
        at=datetime(2026, 8, 15, 0, 1, tzinfo=UTC),
    )


def test_sqlite_run_identity_and_publish_retry_state_are_idempotent(tmp_path: Path) -> None:
    database = Database(tmp_path / "state.db")
    database.initialize()
    run = finished_run()
    queued = RunModel(
        run_id=run.run_id,
        project_id=run.project_id,
        revision=run.revision,
        environment=run.environment,
        runner=run.runner,
        trigger=run.trigger,
        correlation=run.correlation,
    )
    running = queued.transition(RunStatus.RUNNING, at=run.started_at)

    assert database.record_test_run(queued) is True
    assert database.record_test_run(running) is False
    assert database.record_test_run(run, report_path=".qa-auto/runs/run-storage-0001") is False
    assert database.get_test_run(run.run_id) == (
        run,
        ".qa-auto/runs/run-storage-0001",
    )
    with pytest.raises(ValueError, match="immutable run identity"):
        database.record_test_run(queued.model_copy(update={"revision": "different"}))

    payload = {"run_id": run.run_id, "cases": ["case-1"]}
    assert database.record_run_publish(
        run_id=run.run_id,
        destination="pingcode_testhub",
        request_payload=payload,
        status="pending",
    )
    assert not database.record_run_publish(
        run_id=run.run_id,
        destination="pingcode_testhub",
        request_payload=payload,
        status="failed",
        error_code="PARTIAL_SYNC",
    )
    assert not database.record_run_publish(
        run_id=run.run_id,
        destination="pingcode_testhub",
        request_payload=payload,
        status="completed",
        response_ref="remote-plan",
    )
    record = database.get_run_publish(run.run_id, "pingcode_testhub")
    assert record is not None and record["status"] == "completed"
    with pytest.raises(ValueError, match="new payload"):
        database.record_run_publish(
            run_id=run.run_id,
            destination="pingcode_testhub",
            request_payload={"run_id": run.run_id, "cases": ["different"]},
            status="completed",
        )


def test_publish_contract_does_not_guess_library_status_or_unsafe_attachment() -> None:
    run = finished_run("run-contract-0001")
    envelope = RunPublishEnvelope.from_run(
        run,
        project_id="allowlisted-project",
        test_library_id=None,
        confirmation_digest="a" * 64,
    )

    assert envelope.test_library_id is None
    assert envelope.plan is None
    assert envelope.results[0].source_status is CaseStatus.PASSED
    assert envelope.results[0].pingcode_status_id is None
    with pytest.raises(ValidationError, match="safe and relative"):
        AttachmentContract(
            relative_path="../outside.html",
            checksum_sha256="b" * 64,
            size_bytes=10,
        )
