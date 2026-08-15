from __future__ import annotations

import hashlib
import json
import re
import unicodedata

from qa_auto.domain.runs import CaseResult, CaseStatus, TestRun
from qa_auto.security.redaction import redact_text

WHITESPACE = re.compile(r"\s+")
UUID_VALUE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
HEX_ADDRESS = re.compile(r"\b0x[0-9a-f]+\b", re.IGNORECASE)
ISO_TIMESTAMP = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ][0-9:.+-]+(?:Z|[+-]\d{2}:?\d{2})?\b",
    re.IGNORECASE,
)
LINE_NUMBER = re.compile(r"(?i)\bline\s+\d+\b")


def normalize_failure_summary(value: str | None) -> str:
    summary = redact_text(value or "runner reported failure without a summary")
    summary = unicodedata.normalize("NFC", summary)
    summary = UUID_VALUE.sub("<uuid>", summary)
    summary = HEX_ADDRESS.sub("<address>", summary)
    summary = ISO_TIMESTAMP.sub("<timestamp>", summary)
    summary = LINE_NUMBER.sub("line <n>", summary)
    return WHITESPACE.sub(" ", summary).strip()[:4000]


def failure_fingerprint(run: TestRun, result: CaseResult) -> str:
    if result.status not in {CaseStatus.FAILED, CaseStatus.ERROR}:
        raise ValueError("failure fingerprints require a failed or error case result")
    payload = {
        "version": 1,
        "project_id": run.project_id,
        "local_case_id": result.local_case_id,
        "status": result.status.value,
        "summary": normalize_failure_summary(result.failure_summary),
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return f"sha256:{hashlib.sha256(canonical.encode()).hexdigest()}"
