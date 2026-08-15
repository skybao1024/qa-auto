from __future__ import annotations

import hashlib
import xml.etree.ElementTree as ET
from pathlib import Path

from qa_auto.domain.runs import CaseResult, CaseStatus
from qa_auto.runners.base import (
    CollectedResult,
    ConfiguredProcessAdapter,
    RunnerExecution,
    RunnerPlan,
)
from qa_auto.security.redaction import redact_text

MAX_JUNIT_BYTES = 10 * 1024 * 1024


def _duration_ms(value: str | None) -> int:
    if value is None:
        return 0
    try:
        return max(0, round(float(value) * 1000))
    except ValueError:
        return 0


def _summary(element: ET.Element | None) -> str | None:
    if element is None:
        return None
    combined = "\n".join(part for part in (element.get("message"), element.text) if part)
    sanitized = redact_text(combined.strip())
    return sanitized[:4000] or None


def parse_junit(path: Path) -> tuple[CaseResult, ...]:
    if not path.is_file() or path.is_symlink():
        raise ValueError("JUnit result is missing or is not a regular project file")
    raw = path.read_bytes()
    if len(raw) > MAX_JUNIT_BYTES:
        raise ValueError("JUnit result exceeds the 10 MiB safety limit")
    lowered = raw.lower()
    if b"<!doctype" in lowered or b"<!entity" in lowered:
        raise ValueError("JUnit result must not contain DTD or entity declarations")
    try:
        root = ET.fromstring(raw)  # noqa: S314 - DTD/entities rejected above; input is size-capped
    except ET.ParseError as exc:
        raise ValueError("JUnit result is not valid XML") from exc

    results: list[CaseResult] = []
    for testcase in root.iter("testcase"):
        name = testcase.get("name") or "unnamed testcase"
        classname = testcase.get("classname")
        properties = {
            item.get("name"): item.get("value")
            for item in testcase.findall("./properties/property")
            if item.get("name")
        }
        stable_id = properties.get("qa_auto_case_id")
        if not stable_id:
            digest = hashlib.sha256(f"{classname or ''}\0{name}".encode()).hexdigest()[:20]
            stable_id = f"junit-{digest}"
        error = testcase.find("error")
        failure = testcase.find("failure")
        skipped = testcase.find("skipped")
        if error is not None:
            status = CaseStatus.ERROR
            failure_summary = _summary(error)
        elif failure is not None:
            status = CaseStatus.FAILED
            failure_summary = _summary(failure)
        elif skipped is not None:
            status = CaseStatus.SKIPPED
            failure_summary = _summary(skipped)
        else:
            status = CaseStatus.PASSED
            failure_summary = None
        results.append(
            CaseResult(
                local_case_id=stable_id,
                name=redact_text(name)[:500],
                classname=redact_text(classname)[:500] if classname else None,
                status=status,
                duration_ms=_duration_ms(testcase.get("time")),
                failure_summary=failure_summary,
            )
        )
    return tuple(results)


class JUnitResultAdapter(ConfiguredProcessAdapter):
    def __init__(self, framework: str = "junit") -> None:
        super().__init__(framework)

    def collect(self, plan: RunnerPlan, execution: RunnerExecution) -> CollectedResult:
        cases = parse_junit(plan.result_path)
        return CollectedResult(cases=cases, source_path=plan.result_path.as_posix())


class PytestRunnerAdapter(JUnitResultAdapter):
    def __init__(self) -> None:
        super().__init__("pytest")


class PlaywrightRunnerAdapter(JUnitResultAdapter):
    def __init__(self) -> None:
        super().__init__("playwright")
