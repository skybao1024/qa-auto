from __future__ import annotations

import hashlib
from abc import ABC, abstractmethod
from pathlib import Path

from qa_auto.domain.runs import TestRun
from qa_auto.regression.models import (
    RegressionEvidence,
    RegressionOutcomeEnvelope,
    RegressionPublishResult,
    RegressionPublishState,
)
from qa_auto.storage.database import Database

REPORT_FILES = ("report.html", "summary.json", "junit.xml", "run.log")


def _checksum(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def outcome_from_run(
    run: TestRun,
    report_path: Path,
    *,
    project_root: Path,
    project_id: str,
    work_item_id: str,
    confirmed_scope_id: str,
) -> RegressionOutcomeEnvelope:
    expected = project_root.resolve() / ".qa-auto" / "runs" / run.run_id
    if report_path.resolve() != expected or report_path.is_symlink():
        raise ValueError("regression report path does not match the immutable run")
    evidence: list[RegressionEvidence] = []
    for name in REPORT_FILES:
        path = report_path / name
        if not path.is_file() or path.is_symlink():
            raise ValueError("regression report evidence is incomplete or unsafe")
        evidence.append(
            RegressionEvidence(
                relative_path=f".qa-auto/runs/{run.run_id}/{name}",
                checksum_sha256=_checksum(path),
                size_bytes=path.stat().st_size,
            )
        )
    for artifact in run.artifacts:
        evidence.append(
            RegressionEvidence(
                relative_path=f".qa-auto/runs/{run.run_id}/{artifact.relative_path}",
                checksum_sha256=artifact.checksum_sha256,
                size_bytes=artifact.size_bytes,
            )
        )
    return RegressionOutcomeEnvelope(
        run_id=run.run_id,
        confirmed_scope_id=confirmed_scope_id,
        project_id=project_id,
        work_item_id=work_item_id,
        revision=run.revision,
        environment=run.environment,
        source_status=run.status,
        local_case_ids=tuple(item.local_case_id for item in run.case_results),
        evidence=tuple(evidence),
    )


class RegressionPublishAdapter(ABC):
    @abstractmethod
    def publish(self, envelope: RegressionOutcomeEnvelope) -> RegressionPublishResult: ...


class DisabledPingCodeRegressionPublisher(RegressionPublishAdapter):
    """Records disabled publication locally and never performs network I/O."""

    def __init__(self, database: Database) -> None:
        self.database = database

    def publish(self, envelope: RegressionOutcomeEnvelope) -> RegressionPublishResult:
        payload = envelope.model_dump(mode="json")
        created = self.database.record_run_publish(
            run_id=envelope.run_id,
            destination=f"pingcode_bug:{envelope.work_item_id}",
            request_payload=payload,
            status="disabled",
            error_code="LIVE_CONTRACT_UNVERIFIED",
        )
        self.database.audit(
            trace_id=envelope.confirmed_scope_id,
            actor="local_tester",
            action="publish_regression_outcome",
            resource=envelope.work_item_id,
            outcome="disabled" if created else "duplicate_disabled",
        )
        return RegressionPublishResult(
            run_id=envelope.run_id,
            work_item_id=envelope.work_item_id,
            state=RegressionPublishState.DISABLED,
            duplicate=not created,
            reasons=(
                "live PingCode Bug comment/attachment contracts are not verified",
                "live PingCode writes are disabled",
                "the Bug was not closed or changed",
            ),
        )


class MockPingCodeRegressionPublisher(RegressionPublishAdapter):
    """In-memory contract adapter; it never performs network I/O."""

    def __init__(self) -> None:
        self.requests: list[RegressionOutcomeEnvelope] = []

    def publish(self, envelope: RegressionOutcomeEnvelope) -> RegressionPublishResult:
        duplicate = any(
            item.run_id == envelope.run_id and item.work_item_id == envelope.work_item_id
            for item in self.requests
        )
        if not duplicate:
            self.requests.append(envelope)
        return RegressionPublishResult(
            run_id=envelope.run_id,
            work_item_id=envelope.work_item_id,
            state=RegressionPublishState.MOCK,
            duplicate=duplicate,
            reasons=("mock contract only; no PingCode request was sent",),
            remote_evidence_ids=(f"mock-evidence-{envelope.run_id}",),
        )
