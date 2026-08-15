from __future__ import annotations

import hashlib
import html
import json
import mimetypes
import os
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import cast

from qa_auto.domain.runs import Artifact, ArtifactType, CaseStatus, TestRun
from qa_auto.security.redaction import redact, redact_text

MAX_ARTIFACT_BYTES = 25 * 1024 * 1024
MAX_ARTIFACT_TOTAL_BYTES = 100 * 1024 * 1024
ALLOWED_ARTIFACT_SUFFIXES = {
    ".png": ArtifactType.SCREENSHOT,
    ".jpg": ArtifactType.SCREENSHOT,
    ".jpeg": ArtifactType.SCREENSHOT,
    ".webm": ArtifactType.VIDEO,
    ".mp4": ArtifactType.VIDEO,
    ".zip": ArtifactType.TRACE,
    ".trace": ArtifactType.TRACE,
    ".txt": ArtifactType.OTHER,
    ".json": ArtifactType.OTHER,
}


def _atomic_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _checksum(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


class ArtifactCollector:
    def __init__(self, project_root: Path) -> None:
        self.project_root = project_root.resolve()

    def collect(self, run_id: str, sources: tuple[Path, ...]) -> tuple[Artifact, ...]:
        destination = self.project_root / ".qa-auto" / "runs" / run_id / "artifacts"
        destination.mkdir(parents=True, exist_ok=True)
        collected: list[Artifact] = []
        total = 0
        for source in sources:
            resolved_source = source.resolve()
            if (
                not resolved_source.is_relative_to(self.project_root)
                or not resolved_source.exists()
                or resolved_source.is_symlink()
            ):
                continue
            candidates = (
                [resolved_source] if resolved_source.is_file() else resolved_source.rglob("*")
            )
            for candidate in candidates:
                if not candidate.is_file() or candidate.is_symlink():
                    continue
                resolved = candidate.resolve()
                if not resolved.is_relative_to(self.project_root):
                    continue
                artifact_type = ALLOWED_ARTIFACT_SUFFIXES.get(resolved.suffix.casefold())
                if artifact_type is None:
                    continue
                size = resolved.stat().st_size
                if size > MAX_ARTIFACT_BYTES or total + size > MAX_ARTIFACT_TOTAL_BYTES:
                    continue
                digest = _checksum(resolved)
                target_name = f"{digest[:12]}-{resolved.name}"
                target = destination / target_name
                if not target.exists():
                    with resolved.open("rb") as source_handle:
                        _atomic_bytes(target, source_handle.read())
                total += size
                collected.append(
                    Artifact(
                        type=artifact_type,
                        relative_path=f"artifacts/{target_name}",
                        checksum_sha256=digest,
                        size_bytes=size,
                        media_type=mimetypes.guess_type(target_name)[0],
                    )
                )
        return tuple(sorted(collected, key=lambda item: item.relative_path))


class ReportWriter:
    def __init__(self, project_root: Path) -> None:
        self.project_root = project_root.resolve()
        self.runs_root = self.project_root / ".qa-auto" / "runs"

    def write(self, run: TestRun, log: str) -> Path:
        run_dir = self.runs_root / run.run_id
        if not run_dir.resolve().is_relative_to(self.runs_root.resolve()):
            raise ValueError("run report path escapes the project")
        if run_dir.is_symlink():
            raise ValueError("run report directory cannot be a symlink")
        summary_path = run_dir / "summary.json"
        if summary_path.exists():
            existing = json.loads(summary_path.read_text(encoding="utf-8"))
            if existing.get("run", {}).get("run_id") != run.run_id:
                raise ValueError("existing report belongs to a different run")
            return run_dir

        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "artifacts").mkdir(exist_ok=True)
        _atomic_bytes(run_dir / "run.log", redact_text(log).encode())
        _atomic_bytes(run_dir / "junit.xml", self._junit(run))
        _atomic_bytes(run_dir / "report.html", self._html(run).encode())
        summary = {
            "schema": "qa-auto.run-summary/v1",
            "fact_source": "runner_junit",
            "run": redact(run.model_dump(mode="json")),
            "totals": {**run.totals.model_dump(), "total": run.totals.total},
            "files": {
                "html": "report.html",
                "json": "summary.json",
                "junit": "junit.xml",
                "log": "run.log",
                "artifacts": "artifacts/",
            },
        }
        _atomic_bytes(
            summary_path,
            json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True).encode(),
        )
        return run_dir

    @staticmethod
    def _junit(run: TestRun) -> bytes:
        suite = ET.Element(
            "testsuite",
            {
                "name": f"qa-auto:{run.run_id}",
                "tests": str(run.totals.total),
                "failures": str(run.totals.failed),
                "errors": str(run.totals.error),
                "skipped": str(run.totals.skipped),
                "time": f"{sum(item.duration_ms for item in run.case_results) / 1000:.3f}",
            },
        )
        for result in run.case_results:
            case = ET.SubElement(
                suite,
                "testcase",
                {
                    "name": result.name,
                    "classname": result.classname or "qa_auto",
                    "time": f"{result.duration_ms / 1000:.3f}",
                },
            )
            properties = ET.SubElement(case, "properties")
            ET.SubElement(
                properties,
                "property",
                {"name": "qa_auto_case_id", "value": result.local_case_id},
            )
            if result.status is CaseStatus.FAILED:
                ET.SubElement(case, "failure", {"message": result.failure_summary or "failed"})
            elif result.status is CaseStatus.ERROR:
                ET.SubElement(case, "error", {"message": result.failure_summary or "error"})
            elif result.status is CaseStatus.SKIPPED:
                ET.SubElement(case, "skipped", {"message": result.failure_summary or "skipped"})
        return cast(bytes, ET.tostring(suite, encoding="utf-8", xml_declaration=True))

    @staticmethod
    def _html(run: TestRun) -> str:
        rows = []
        for result in run.case_results:
            evidence = ", ".join(
                f'<a href="{html.escape(item.artifact_name, quote=True)}">evidence</a>'
                for item in result.evidence
            )
            rows.append(
                "<tr>"
                f"<td>{html.escape(result.local_case_id)}</td>"
                f"<td>{html.escape(result.name)}</td>"
                f"<td>{html.escape(result.status.value)}</td>"
                f"<td>{result.duration_ms}</td>"
                f"<td>{html.escape(result.failure_summary or '')}</td>"
                f"<td>{evidence}</td>"
                "</tr>"
            )
        return """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>QA Auto report</title>
<style>body{font-family:system-ui;margin:2rem;color:#172033}table{border-collapse:collapse;width:100%}
th,td{border:1px solid #d8dee9;padding:.5rem;text-align:left}th{background:#eef2f7}</style></head>
<body>""" + (
            f"<h1>QA Auto run {html.escape(run.run_id)}</h1>"
            f"<p>Status: <strong>{html.escape(run.status.value)}</strong></p>"
            f"<p>Project: {html.escape(run.project_id)} · Revision: {html.escape(run.revision)} · "
            f"Environment: {html.escape(run.environment)}</p>"
            f"<p>Passed {run.totals.passed}, failed {run.totals.failed}, "
            f"skipped {run.totals.skipped}, error {run.totals.error}</p>"
            "<table><thead><tr><th>ID</th><th>Case</th><th>Status</th><th>ms</th>"
            "<th>Failure</th><th>Evidence</th></tr></thead><tbody>"
            + "".join(rows)
            + "</tbody></table></body></html>"
        )
