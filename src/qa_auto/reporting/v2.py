from __future__ import annotations

import hashlib
import html
import json
import os
import tempfile
import xml.etree.ElementTree as ET
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, cast

from qa_auto.config_v2 import load_config_model
from qa_auto.runtime import RuntimeContext
from qa_auto.security.redaction import redact_text
from qa_auto.services.case_lifecycle import CaseLifecycleError, load_case_index
from qa_auto.web.execution import (
    LoadedWebRunResult,
    WebCaseExecutionResult,
    WebRunExecutionError,
    WebRunExecutionService,
)

ReportFormat = Literal["html", "json", "junit"]
ReportingErrorCode = Literal[
    "RUN_NOT_FOUND",
    "REPORT_INCOMPLETE",
    "VALIDATION_FAILED",
    "RAW_RESULTS_MISSING",
    "AUTHORIZATION_REQUIRED",
    "SCOPE_MISMATCH",
    "RAW_RESULTS_CHANGED",
    "LOCAL_WRITE_FAILED",
    "SECRET_REDACTION_FAILED",
    "WORKSPACE_INCOMPLETE",
]

MAX_PREVIEWS = 128
PREVIEW_LIFETIME = timedelta(minutes=15)
MAX_HANDOFF_RUNS = 50
MAX_ARTIFACT_BYTES = 8_388_608
FORMAT_FILES: dict[ReportFormat, str] = {
    "html": "report.html",
    "json": "report.json",
    "junit": "junit.xml",
}
STATUS_LABELS = {
    "passed": "通过",
    "failed": "失败",
    "error": "错误",
    "skipped": "跳过",
    "cancelled": "取消",
}


class V2ReportingError(ValueError):
    def __init__(self, code: ReportingErrorCode, message: str, *, recovery: str) -> None:
        super().__init__(f"{code}: {message} Recovery: {recovery}")
        self.code = code
        self.message = message
        self.recovery = recovery


@dataclass(frozen=True)
class _ReportPreview:
    preview_id: str
    scope_digest: str
    run_id: str
    formats: tuple[ReportFormat, ...]
    raw_checksum: str
    output_observations: tuple[tuple[str, str], ...]
    expires_at: datetime


@dataclass(frozen=True)
class _HandoffPreview:
    preview_id: str
    scope_digest: str
    content: str
    output_path: str
    input_observations: tuple[tuple[str, str], ...]
    output_observation: str
    references: dict[str, object]
    expires_at: datetime


_REPORT_PREVIEWS: OrderedDict[tuple[str, str], _ReportPreview] = OrderedDict()
_HANDOFF_PREVIEWS: OrderedDict[tuple[str, str], _HandoffPreview] = OrderedDict()
_REPORT_RESULTS: dict[tuple[str, str], dict[str, object]] = {}
_HANDOFF_RESULTS: dict[tuple[str, str], dict[str, object]] = {}


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _digest(value: object) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _checksum_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _checksum_file(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise V2ReportingError(
            "VALIDATION_FAILED",
            "a report input or output is not a safe regular file",
            recovery="remove symbolic links or non-file assets and retry",
        )
    try:
        if path.stat().st_size > MAX_ARTIFACT_BYTES:
            raise OSError("artifact too large")
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(65_536), b""):
                digest.update(block)
        return digest.hexdigest()
    except OSError as exc:
        raise V2ReportingError(
            "VALIDATION_FAILED",
            "a report input or output cannot be read safely",
            recovery="repair the workspace-local artifact and retry",
        ) from exc


def _relative_reference(run_id: str, filename: str) -> str:
    return f"qa-tests/runs/{run_id}/{filename}"


def _observe_output(path: Path) -> str:
    if not os.path.lexists(path):
        return "absent"
    return f"sha256:{_checksum_file(path)}"


def _atomic_write(context: RuntimeContext, target: Path, content: bytes) -> None:
    if target.is_symlink():
        raise V2ReportingError(
            "LOCAL_WRITE_FAILED",
            "a confirmed report target became a symbolic link",
            recovery="remove the unsafe target and generate a fresh preview",
        )
    try:
        parent = target.parent.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise V2ReportingError(
            "LOCAL_WRITE_FAILED",
            "a confirmed report target parent is unavailable",
            recovery="repair the workspace directories and generate a fresh preview",
        ) from exc
    if not parent.is_dir() or not parent.is_relative_to(context.workspace_root):
        raise V2ReportingError(
            "LOCAL_WRITE_FAILED",
            "a confirmed report target escaped workspace_root",
            recovery="repair the workspace directories and generate a fresh preview",
        )
    descriptor, temporary_name = tempfile.mkstemp(prefix=".qa-auto-report-", dir=parent)
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    except OSError as exc:
        raise V2ReportingError(
            "LOCAL_WRITE_FAILED",
            "the confirmed local report could not be written atomically",
            recovery="repair workspace permissions and generate a fresh preview",
        ) from exc
    finally:
        if temporary.exists():
            temporary.unlink()


def _store_preview[PreviewT](
    cache: OrderedDict[tuple[str, str], PreviewT],
    key: tuple[str, str],
    value: PreviewT,
) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > MAX_PREVIEWS:
        cache.popitem(last=False)


def _case_titles(context: RuntimeContext) -> dict[str, str]:
    try:
        return {
            case_id: redact_text(case.title)
            for case_id, (case, _path) in load_case_index(context).items()
        }
    except CaseLifecycleError as exc:
        raise V2ReportingError(
            "WORKSPACE_INCOMPLETE",
            "the local Case v2 index cannot be read safely",
            recovery="repair the case assets before generating reports or handoff",
        ) from exc


def _report_model(
    loaded: LoadedWebRunResult,
    titles: dict[str, str],
) -> dict[str, object]:
    cases: list[dict[str, object]] = []
    for item in loaded.outcome.cases:
        cases.append(
            {
                "case_id": item.case_id,
                "title": titles.get(item.case_id, item.case_id),
                "status": item.status,
                "duration_ms": item.duration_ms,
                "steps": [step.model_dump(mode="json") for step in item.steps],
            }
        )
    return {
        "schema": "qa-auto.report/v2",
        "run_id": str(loaded.raw["run_id"]),
        "status": loaded.outcome.status,
        "started_at": loaded.outcome.started_at.astimezone(UTC).isoformat(),
        "finished_at": loaded.outcome.finished_at.astimezone(UTC).isoformat(),
        "totals": loaded.totals,
        "cases": cases,
        "raw_results_checksum": _checksum_file(loaded.raw_path),
    }


def _json_report(model: dict[str, object]) -> bytes:
    return (
        json.dumps(model, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")


def _html_report(model: dict[str, object]) -> bytes:
    totals = model["totals"]
    cases = model["cases"]
    assert isinstance(totals, dict)
    assert isinstance(cases, list)
    sections: list[str] = []
    for case in cases:
        assert isinstance(case, dict)
        steps = case["steps"]
        assert isinstance(steps, list)
        rows = []
        for step in steps:
            assert isinstance(step, dict)
            message = step.get("message") or step.get("error_code") or ""
            rows.append(
                "<tr>"
                f"<td>{html.escape(str(step['step_id']))}</td>"
                f"<td>{html.escape(STATUS_LABELS[str(step['status'])])}</td>"
                f"<td>{html.escape(str(message))}</td>"
                "</tr>"
            )
        sections.append(
            "<section>"
            f"<h2>{html.escape(str(case['title']))}</h2>"
            f"<p>结果: <strong>{html.escape(STATUS_LABELS[str(case['status'])])}</strong>; "
            f"耗时: {int(case['duration_ms'])} ms</p>"
            "<table><thead><tr><th>步骤</th><th>结果</th><th>说明</th></tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table></section>"
        )
    status = STATUS_LABELS[str(model["status"])]
    document = (
        '<!doctype html>\n<html lang="zh-CN"><head><meta charset="utf-8">'
        "<title>QA Auto 测试报告</title>\n<style>"
        "body{font-family:system-ui,sans-serif;max-width:1080px;margin:40px auto;"
        "padding:0 20px;color:#18212f}table{border-collapse:collapse;width:100%}"
        "th,td{border:1px solid #d9dee7;padding:8px;text-align:left}"
        "section{margin-top:28px}</style>\n</head><body><h1>QA Auto 测试报告</h1>\n"
        f"<p>测试结果: <strong>{html.escape(status)}</strong></p>\n"
        f"<p>共 {totals['total']} 条: 通过 {totals['passed']}, "
        f"失败 {totals['failed']}, 错误 {totals['error']}, "
        f"跳过 {totals['skipped']}, 取消 {totals['cancelled']}。</p>\n"
        f"{''.join(sections)}</body></html>\n"
    )
    return document.encode("utf-8")


def _failure_text(case: WebCaseExecutionResult) -> str:
    messages = [
        step.message or step.error_code
        for step in case.steps
        if step.status in {"failed", "error", "cancelled"}
        and (step.message or step.error_code)
    ]
    return redact_text("; ".join(str(item) for item in messages) or STATUS_LABELS[case.status])


def _junit_report(model: dict[str, object], loaded: LoadedWebRunResult) -> bytes:
    totals = loaded.totals
    suite = ET.Element(
        "testsuite",
        {
            "name": "QA Auto Web",
            "tests": str(totals["total"]),
            "failures": str(totals["failed"]),
            "errors": str(totals["error"]),
            "skipped": str(totals["skipped"] + totals["cancelled"]),
        },
    )
    case_entries = model["cases"]
    assert isinstance(case_entries, list)
    titles = {
        str(item["case_id"]): str(item["title"])
        for item in case_entries
        if isinstance(item, dict)
    }
    for case in loaded.outcome.cases:
        node = ET.SubElement(
            suite,
            "testcase",
            {
                "classname": "qa-auto.web",
                "name": titles.get(case.case_id, case.case_id),
                "time": f"{case.duration_ms / 1000:.3f}",
            },
        )
        if case.status == "failed":
            ET.SubElement(node, "failure", {"message": "测试失败"}).text = _failure_text(case)
        elif case.status == "error":
            ET.SubElement(node, "error", {"message": "执行错误"}).text = _failure_text(case)
        elif case.status == "skipped":
            ET.SubElement(node, "skipped", {"message": "已跳过"})
        elif case.status == "cancelled":
            ET.SubElement(
                node,
                "skipped",
                {"message": "已取消", "qa_auto_status": "cancelled"},
            )
    ET.indent(suite, space="  ")
    return cast(bytes, ET.tostring(suite, encoding="utf-8", xml_declaration=True)) + b"\n"


def _run_log(model: dict[str, object]) -> bytes:
    totals = model["totals"]
    assert isinstance(totals, dict)
    lines = [
        f"测试结果: {STATUS_LABELS[str(model['status'])]}",
        (
            f"汇总: 共 {totals['total']}, 通过 {totals['passed']}, 失败 {totals['failed']}, "
            f"错误 {totals['error']}, 跳过 {totals['skipped']}, 取消 {totals['cancelled']}"
        ),
    ]
    cases = model["cases"]
    assert isinstance(cases, list)
    for case in cases:
        assert isinstance(case, dict)
        lines.append(f"- {case['title']}: {STATUS_LABELS[str(case['status'])]}")
    return (redact_text("\n".join(lines)) + "\n").encode("utf-8")


class V2ReportingService:
    def __init__(
        self,
        context: RuntimeContext,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.context = context
        self.clock = clock or (lambda: datetime.now(UTC))
        self.web_runs = WebRunExecutionService(context)

    @property
    def _workspace_key(self) -> str:
        return str(self.context.workspace_root)

    def _load(self, run_id: str, *, preview: bool = False) -> LoadedWebRunResult:
        try:
            return self.web_runs.load_terminal_result(run_id)
        except WebRunExecutionError as exc:
            code: ReportingErrorCode
            if exc.code == "RUN_NOT_FOUND":
                code = "RUN_NOT_FOUND"
            elif preview and exc.code == "REPORT_INCOMPLETE":
                code = "RAW_RESULTS_MISSING"
            elif exc.code == "VALIDATION_FAILED":
                code = "VALIDATION_FAILED"
            else:
                code = "REPORT_INCOMPLETE"
            raise V2ReportingError(code, exc.message, recovery=exc.recovery) from exc

    def _formats(self, formats: Iterable[str] | None) -> tuple[ReportFormat, ...]:
        selected = tuple(formats) if formats is not None else load_config_model(
            self.context
        ).reporting.formats
        if (
            not selected
            or len(selected) != len(set(selected))
            or any(item not in FORMAT_FILES for item in selected)
        ):
            raise V2ReportingError(
                "VALIDATION_FAILED",
                "report formats must be a unique non-empty subset of html, json, and junit",
                recovery="select one or more configured report formats",
            )
        return cast(tuple[ReportFormat, ...], selected)

    def preview_report(
        self,
        run_id: str,
        formats: Iterable[str] | None = None,
    ) -> dict[str, object]:
        loaded = self._load(run_id, preview=True)
        selected = self._formats(formats)
        raw_checksum = _checksum_file(loaded.raw_path)
        names = (*(FORMAT_FILES[item] for item in selected), "run.log")
        observations = tuple(
            (name, _observe_output(loaded.run_dir / name)) for name in names
        )
        scope = {
            "operation": "report_generation_v2",
            "workspace_root": self._workspace_key,
            "run_id": run_id,
            "formats": selected,
            "raw_checksum": raw_checksum,
            "outputs": observations,
        }
        digest = _digest(scope)
        preview = _ReportPreview(
            preview_id=f"report-generation-{digest}",
            scope_digest=f"sha256:{digest}",
            run_id=run_id,
            formats=selected,
            raw_checksum=raw_checksum,
            output_observations=observations,
            expires_at=self.clock().astimezone(UTC) + PREVIEW_LIFETIME,
        )
        key = (self._workspace_key, preview.preview_id)
        _store_preview(_REPORT_PREVIEWS, key, preview)
        return {
            "preview_id": preview.preview_id,
            "scope_digest": preview.scope_digest,
            "raw_checksum": raw_checksum,
            "outputs": [_relative_reference(run_id, name) for name in names],
        }

    def _render_reports(
        self,
        loaded: LoadedWebRunResult,
        formats: tuple[ReportFormat, ...],
    ) -> dict[str, bytes]:
        model = _report_model(loaded, _case_titles(self.context))
        rendered: dict[str, bytes] = {"run.log": _run_log(model)}
        for item in formats:
            name = FORMAT_FILES[item]
            if item == "json":
                rendered[name] = _json_report(model)
            elif item == "html":
                rendered[name] = _html_report(model)
            else:
                rendered[name] = _junit_report(model, loaded)
        return rendered

    def apply_report(
        self,
        *,
        preview_id: str,
        scope_digest: str,
        confirmed: bool,
    ) -> dict[str, object]:
        if not confirmed:
            raise V2ReportingError(
                "AUTHORIZATION_REQUIRED",
                "the exact local report generation was not confirmed",
                recovery="confirm generating the tester-facing reports",
            )
        key = (self._workspace_key, preview_id)
        prior_result = _REPORT_RESULTS.get(key)
        if prior_result is not None:
            checksums = prior_result["checksums"]
            assert isinstance(checksums, dict)
            if any(
                _checksum_file(self.context.workspace_root / str(reference)) != checksum
                for reference, checksum in checksums.items()
            ):
                raise V2ReportingError(
                    "SCOPE_MISMATCH",
                    "a previously generated report changed after the operation completed",
                    recovery="generate a fresh report preview",
                )
            return dict(prior_result)
        preview = _REPORT_PREVIEWS.get(key)
        if (
            preview is None
            or preview.scope_digest != scope_digest
            or self.clock().astimezone(UTC) > preview.expires_at
        ):
            raise V2ReportingError(
                "SCOPE_MISMATCH",
                "the exact report preview is stale or unavailable",
                recovery="generate a fresh report preview",
            )
        try:
            loaded = self._load(preview.run_id)
        except V2ReportingError as exc:
            raise V2ReportingError(
                "RAW_RESULTS_CHANGED",
                "the raw test results became unavailable after report preview",
                recovery="inspect the run and generate a fresh report preview",
            ) from exc
        if _checksum_file(loaded.raw_path) != preview.raw_checksum:
            raise V2ReportingError(
                "RAW_RESULTS_CHANGED",
                "the raw test results changed after report preview",
                recovery="inspect the run and generate a fresh report preview",
            )
        current = tuple(
            (name, _observe_output(loaded.run_dir / name))
            for name, _fingerprint in preview.output_observations
        )
        if current != preview.output_observations:
            raise V2ReportingError(
                "SCOPE_MISMATCH",
                "a report target changed after preview",
                recovery="generate a fresh report preview without overwriting unknown changes",
            )
        rendered = self._render_reports(loaded, preview.formats)
        for name, content in rendered.items():
            _atomic_write(self.context, loaded.run_dir / name, content)
        ordered_names = [FORMAT_FILES[item] for item in preview.formats] + ["run.log"]
        reports = [_relative_reference(preview.run_id, name) for name in ordered_names]
        checksums = {
            reference: _checksum_bytes(rendered[name])
            for reference, name in zip(reports, ordered_names, strict=True)
        }
        result: dict[str, object] = {
            "operation_id": f"report-{preview_id.removeprefix('report-generation-')}",
            "run_id": preview.run_id,
            "reports": reports,
            "checksums": checksums,
        }
        _REPORT_RESULTS[key] = result
        return dict(result)

    def get_report(
        self,
        run_id: str,
        format: str | None = None,
    ) -> dict[str, object]:
        loaded = self._load(run_id)
        if format is None:
            formats = self._formats(None)
        else:
            formats = self._formats((format,))
        names = [FORMAT_FILES[item] for item in formats]
        if format is None:
            names.append("run.log")
        references = [_relative_reference(run_id, name) for name in names]
        try:
            checksums = {
                reference: _checksum_file(loaded.run_dir / name)
                for reference, name in zip(references, names, strict=True)
            }
        except V2ReportingError as exc:
            raise V2ReportingError(
                "REPORT_INCOMPLETE",
                "one or more requested tester-facing reports are missing or unsafe",
                recovery="preview and apply report generation for this run",
            ) from exc
        return {
            "run_id": run_id,
            "status": loaded.outcome.status,
            "reports": references,
            "checksums": checksums,
            "raw_results": {
                "reference": _relative_reference(run_id, "raw-results.json"),
                "checksum": _checksum_file(loaded.raw_path),
            },
            "totals": loaded.totals,
        }

    def _selected_runs(self, run_ids: Iterable[str] | None) -> tuple[str, ...]:
        if run_ids is None:
            runs_root = self.context.workspace_root / "qa-tests" / "runs"
            if runs_root.is_symlink() or not runs_root.is_dir():
                raise V2ReportingError(
                    "WORKSPACE_INCOMPLETE",
                    "the local runs directory is missing or unsafe",
                    recovery="repair the initialized QA Auto workspace",
                )
            selected = tuple(
                path.name
                for path in sorted(runs_root.iterdir(), reverse=True)
                if path.is_dir() and not path.is_symlink() and path.name.startswith("web-run-")
            )[:20]
        else:
            selected = tuple(run_ids)
        if len(selected) > MAX_HANDOFF_RUNS or len(selected) != len(set(selected)):
            raise V2ReportingError(
                "VALIDATION_FAILED",
                "handoff run selection must contain at most 50 unique runs",
                recovery="select a smaller unique set of completed runs",
            )
        return selected

    def _workspace_inputs(self) -> tuple[tuple[str, str], ...]:
        roots = (
            self.context.workspace_root / "qa-tests" / "sources",
            self.context.workspace_root / "qa-tests" / "cases",
        )
        observations: list[tuple[str, str]] = []
        for root in roots:
            if root.is_symlink() or not root.is_dir():
                raise V2ReportingError(
                    "WORKSPACE_INCOMPLETE",
                    "a tester-facing QA Auto asset directory is missing or unsafe",
                    recovery="repair the initialized workspace before handoff",
                )
            for path in sorted(root.rglob("*")):
                if path.is_symlink():
                    raise V2ReportingError(
                        "WORKSPACE_INCOMPLETE",
                        "a handoff source contains a symbolic link",
                        recovery="replace it with a workspace-owned regular file",
                    )
                if path.is_file():
                    observations.append(
                        (
                            path.relative_to(self.context.workspace_root).as_posix(),
                            _checksum_file(path),
                        )
                    )
        return tuple(observations)

    def _handoff_content(
        self,
        loaded_runs: tuple[LoadedWebRunResult, ...],
        *,
        generated_at: datetime,
    ) -> tuple[str, dict[str, object]]:
        try:
            cases = load_case_index(self.context)
        except CaseLifecycleError as exc:
            raise V2ReportingError(
                "WORKSPACE_INCOMPLETE",
                "the local Case v2 index cannot be summarized safely",
                recovery="repair the case assets before handoff",
            ) from exc
        counts = {"draft": 0, "approved": 0, "deprecated": 0}
        titles: dict[str, str] = {}
        for case_id, (case_v2, _path) in cases.items():
            counts[case_v2.status] += 1
            titles[case_id] = redact_text(case_v2.title)
        source_count = len(
            {
                source.snapshot_ref
                for case_v2, _path in cases.values()
                for source in case_v2.source_refs
            }
        )
        lines = [
            "# QA Auto 测试交接",
            "",
            f"生成时间: {generated_at.astimezone(UTC).strftime('%Y-%m-%d %H:%M UTC')}",
            "",
            "## 用例",
            "",
            f"- 需求来源: {source_count} 个",
            f"- 用例总数: {len(cases)} 条",
            f"- 已批准: {counts['approved']} 条",
            f"- 待审核: {counts['draft']} 条",
            f"- 已弃用: {counts['deprecated']} 条",
            "",
            "## 测试结果",
            "",
        ]
        if loaded_runs:
            lines.extend(
                [
                    "| 运行 | 结果 | 总计 | 通过 | 失败 | 错误 | 跳过 | 取消 |",
                    "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
                ]
            )
            for index, loaded in enumerate(loaded_runs, start=1):
                totals = loaded.totals
                lines.append(
                    f"| 运行 {index} | {STATUS_LABELS[loaded.outcome.status]} | "
                    f"{totals['total']} | {totals['passed']} | {totals['failed']} | "
                    f"{totals['error']} | {totals['skipped']} | {totals['cancelled']} |"
                )
        else:
            lines.append("- 尚无本地测试结果。")
        lines.extend(["", "## 需要关注", ""])
        issues = 0
        for loaded in loaded_runs:
            for web_case in loaded.outcome.cases:
                if web_case.status not in {"failed", "error", "cancelled"}:
                    continue
                issues += 1
                title = titles.get(web_case.case_id, "未命名测试用例")
                lines.append(
                    f"- {title}: {STATUS_LABELS[web_case.status]}。{_failure_text(web_case)}"
                )
        if issues == 0:
            lines.append("- 未发现失败、错误或取消结果。")
        lines.extend(
            [
                "",
                "## 当前边界",
                "",
                "- 本交接只汇总本地用例与测试结果。",
                "- PingCode 写入: 未由此次交接执行。",
                "- 测试证据保留在对应的本地测试报告中。",
                "",
            ]
        )
        content = redact_text("\n".join(lines))
        if redact_text(content) != content:
            raise V2ReportingError(
                "SECRET_REDACTION_FAILED",
                "the handoff content could not be proven stable after redaction",
                recovery="remove secret-like text from local case or result content",
            )
        references: dict[str, object] = {
            "sources": source_count,
            "cases": len(cases),
            "runs": [str(loaded.raw["run_id"]) for loaded in loaded_runs],
            "bug_mappings": 0,
        }
        return content, references

    def preview_handoff(
        self,
        run_ids: Iterable[str] | None = None,
    ) -> dict[str, object]:
        selected = self._selected_runs(run_ids)
        loaded = tuple(self._load(run_id) for run_id in selected)
        now = self.clock().astimezone(UTC)
        content, references = self._handoff_content(loaded, generated_at=now)
        inputs = list(self._workspace_inputs())
        inputs.extend(
            (
                _relative_reference(str(item.raw["run_id"]), "raw-results.json"),
                _checksum_file(item.raw_path),
            )
            for item in loaded
        )
        output_path = (
            "qa-tests/handoffs/qa-auto-handoff-"
            f"{now.strftime('%Y%m%dT%H%M%SZ')}.md"
        )
        output = self.context.workspace_root / output_path
        observation = _observe_output(output)
        scope = {
            "operation": "handoff_generation_v2",
            "workspace_root": self._workspace_key,
            "content_checksum": _checksum_bytes(content.encode("utf-8")),
            "inputs": inputs,
            "output_path": output_path,
            "output_observation": observation,
        }
        digest = _digest(scope)
        preview = _HandoffPreview(
            preview_id=f"handoff-generation-{digest}",
            scope_digest=f"sha256:{digest}",
            content=content,
            output_path=output_path,
            input_observations=tuple(inputs),
            output_observation=observation,
            references=references,
            expires_at=now + PREVIEW_LIFETIME,
        )
        key = (self._workspace_key, preview.preview_id)
        _store_preview(_HANDOFF_PREVIEWS, key, preview)
        return {
            "preview_id": preview.preview_id,
            "scope_digest": preview.scope_digest,
            "content": content,
            "references": references,
            "output_path": output_path,
        }

    def _current_input_observations(
        self,
        preview: _HandoffPreview,
    ) -> tuple[tuple[str, str], ...]:
        observations = list(self._workspace_inputs())
        for reference, _checksum in preview.input_observations:
            if reference.startswith("qa-tests/runs/"):
                path = self.context.workspace_root / reference
                observations.append((reference, _checksum_file(path)))
        return tuple(observations)

    def apply_handoff(
        self,
        *,
        preview_id: str,
        scope_digest: str,
        confirmed: bool,
    ) -> dict[str, object]:
        if not confirmed:
            raise V2ReportingError(
                "AUTHORIZATION_REQUIRED",
                "the exact tester handoff was not confirmed",
                recovery="confirm writing the displayed handoff summary",
            )
        key = (self._workspace_key, preview_id)
        prior_result = _HANDOFF_RESULTS.get(key)
        if prior_result is not None:
            handoff_path = self.context.workspace_root / str(prior_result["handoff_path"])
            if _checksum_file(handoff_path) != prior_result["checksum"]:
                raise V2ReportingError(
                    "SCOPE_MISMATCH",
                    "the previously generated handoff changed after completion",
                    recovery="generate and review a fresh handoff summary",
                )
            return dict(prior_result)
        preview = _HANDOFF_PREVIEWS.get(key)
        if (
            preview is None
            or preview.scope_digest != scope_digest
            or self.clock().astimezone(UTC) > preview.expires_at
        ):
            raise V2ReportingError(
                "SCOPE_MISMATCH",
                "the exact handoff preview is stale or unavailable",
                recovery="generate and review a fresh handoff summary",
            )
        try:
            current_inputs = self._current_input_observations(preview)
        except V2ReportingError as exc:
            raise V2ReportingError(
                "SCOPE_MISMATCH",
                "a handoff input changed after preview",
                recovery="generate and review a fresh handoff summary",
            ) from exc
        output = self.context.workspace_root / preview.output_path
        if (
            current_inputs != preview.input_observations
            or _observe_output(output) != preview.output_observation
        ):
            raise V2ReportingError(
                "SCOPE_MISMATCH",
                "the exact handoff inputs or output changed after preview",
                recovery="generate and review a fresh handoff summary",
            )
        content = preview.content.encode("utf-8")
        if redact_text(preview.content) != preview.content:
            raise V2ReportingError(
                "SECRET_REDACTION_FAILED",
                "the confirmed handoff is not safely redacted",
                recovery="generate a fresh handoff after removing secret-like text",
            )
        _atomic_write(self.context, output, content)
        checksum = _checksum_bytes(content)
        result: dict[str, object] = {
            "operation_id": f"handoff-{preview_id.removeprefix('handoff-generation-')}",
            "handoff_path": preview.output_path,
            "checksum": checksum,
        }
        _HANDOFF_RESULTS[key] = result
        return dict(result)
