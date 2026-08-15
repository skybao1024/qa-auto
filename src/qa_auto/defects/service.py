from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from pathlib import Path

from qa_auto.config import load_config
from qa_auto.defects.fingerprint import failure_fingerprint, normalize_failure_summary
from qa_auto.defects.models import (
    DefectDraft,
    DefectDraftCandidate,
    DefectDraftPreview,
    DefectDraftRecordResult,
    DefectDuplicateMatch,
    DefectEvidence,
    FailureFact,
)
from qa_auto.defects.publish import DisabledPingCodeDefectPublisher
from qa_auto.domain.runs import TERMINAL_STATUSES, CaseStatus
from qa_auto.security.redaction import redact_text
from qa_auto.storage.database import Database

WHITESPACE = re.compile(r"\s+")


def _digest(payload: object) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _safe_title(case_name: str) -> str:
    value = WHITESPACE.sub(" ", unicodedata.normalize("NFC", redact_text(case_name))).strip()
    return f"[QA Auto] {value[:220]} failed"[:255]


class DefectDraftService:
    def __init__(self, database: Database, project_root: Path) -> None:
        self.database = database
        self.project_root = project_root.resolve()

    def preview(self, run_id: str, *, dedup_window: str | None = None) -> DefectDraftPreview:
        stored = self.database.get_test_run(run_id)
        if stored is None:
            raise ValueError("test run not found")
        run, report_path = stored
        if run.status not in TERMINAL_STATUSES:
            raise ValueError("defect drafts require a terminal test run")
        expected_report = self.project_root / ".qa-auto" / "runs" / run.run_id
        resolved_report = Path(report_path).resolve() if report_path is not None else None
        if (
            resolved_report != expected_report.resolve()
            or not expected_report.is_dir()
            or expected_report.is_symlink()
            or not (expected_report / "summary.json").is_file()
            or (expected_report / "summary.json").is_symlink()
        ):
            raise ValueError("defect drafts require a committed local report")
        config = load_config(self.project_root / "qa-auto.yaml")
        window = dedup_window or config.regression.defect_dedup_window
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", window):
            raise ValueError("defect dedup window must be a controlled label")

        candidates: list[DefectDraftCandidate] = []
        for result in run.case_results:
            if result.status not in {CaseStatus.FAILED, CaseStatus.ERROR}:
                continue
            fingerprint = failure_fingerprint(run, result)
            identity = {
                "project_id": run.project_id,
                "fingerprint": fingerprint,
                "dedup_window": window,
            }
            stable = _digest(identity)
            disabled_reasons = [
                "live PingCode work-item create contract is not verified",
                "live PingCode writes are disabled",
                "Bug type, state, property, and attachment fields are not verified",
            ]
            if config.pingcode.project_id is None:
                disabled_reasons.append("pingcode project_id is not configured")
            draft = DefectDraft(
                draft_id=f"defect-draft-{stable[:32]}",
                idempotency_key=f"defect:{stable}",
                local_project_id=run.project_id,
                pingcode_project_id=config.pingcode.project_id,
                dedup_window=window,
                source_run_id=run.run_id,
                revision=run.revision,
                environment=run.environment,
                title=_safe_title(result.name),
                failure=FailureFact(
                    fingerprint=fingerprint,
                    local_case_id=result.local_case_id,
                    case_name=redact_text(result.name),
                    status=result.status,
                    normalized_failure_summary=normalize_failure_summary(result.failure_summary),
                ),
                evidence=DefectEvidence(
                    run_id=run.run_id,
                    report_relative_path=f".qa-auto/runs/{run.run_id}/",
                    files=("report.html", "summary.json", "junit.xml", "run.log"),
                ),
                disabled_reasons=tuple(disabled_reasons),
            )
            existing_record = self.database.get_defect_draft(
                project_id=run.project_id,
                failure_fingerprint=fingerprint,
                dedup_window=window,
            )
            duplicate = None
            if existing_record is not None:
                existing, status = existing_record
                duplicate = DefectDuplicateMatch(
                    draft_id=existing.draft_id,
                    source_run_id=existing.source_run_id,
                    status=status,
                )
            candidates.append(DefectDraftCandidate(draft=draft, duplicate=duplicate))
        if not candidates:
            raise ValueError("test run has no failed or error case results")
        preview_payload = [item.draft.model_dump(mode="json") for item in candidates]
        return DefectDraftPreview(
            preview_id=f"defect-preview-{_digest(preview_payload)[:32]}",
            run_id=run.run_id,
            candidates=tuple(candidates),
        )

    def record(
        self,
        run_id: str,
        *,
        confirmed_preview_id: str,
        confirmed: bool,
        dedup_window: str | None = None,
    ) -> DefectDraftRecordResult:
        preview = self.preview(run_id, dedup_window=dedup_window)
        if not confirmed or confirmed_preview_id != preview.preview_id:
            raise ValueError("exact defect draft preview was not explicitly confirmed")
        publisher = DisabledPingCodeDefectPublisher(self.database)
        results = tuple(
            publisher.publish(candidate.draft, trace_id=preview.preview_id)
            for candidate in preview.candidates
        )
        return DefectDraftRecordResult(
            preview_id=preview.preview_id,
            run_id=run_id,
            results=results,
        )
