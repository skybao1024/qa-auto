from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from qa_auto.config import FrameworkConfig, FrameworkKind, load_config
from qa_auto.domain.runs import (
    Artifact,
    CaseResult,
    CaseStatus,
    RunCorrelation,
    RunnerInfo,
    RunStatus,
    RunTrigger,
    TestRun,
    TriggerKind,
)
from qa_auto.reporting import ArtifactCollector, ReportWriter
from qa_auto.runners import (
    ExecutionOutcome,
    JUnitResultAdapter,
    PlaywrightRunnerAdapter,
    PytestRunnerAdapter,
    TestRunnerAdapter,
)
from qa_auto.security.redaction import redact_text
from qa_auto.storage.database import Database


class RunPreview(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    scope_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    framework: FrameworkKind
    selection: str | None
    command_argv: tuple[str, ...]
    working_directory: str
    timeout_seconds: int
    environment: str
    revision: str
    runner_available: bool
    requires_confirmation: bool = True
    side_effects: tuple[str, ...] = (
        "executes project-owned test code locally",
        "creates or recovers an immutable .qa-auto/runs/<run_id>/ report directory",
        "writes local SQLite run and audit metadata",
        "does not write to PingCode",
    )


class AutomationService:
    def __init__(
        self,
        database: Database,
        project_root: Path,
        adapters: dict[str, TestRunnerAdapter] | None = None,
    ) -> None:
        self.database = database
        self.project_root = project_root.resolve()
        self.adapters = adapters or {
            "pytest": PytestRunnerAdapter(),
            "playwright": PlaywrightRunnerAdapter(),
            "junit": JUnitResultAdapter(),
        }

    def _framework_config(self, framework: str) -> FrameworkConfig:
        config = load_config(self.project_root / "qa-auto.yaml")
        matches = [item for item in config.frameworks if item.type == framework]
        if len(matches) != 1:
            raise ValueError("framework must have exactly one qa-auto.yaml command template")
        return matches[0]

    def preview(
        self,
        *,
        framework: FrameworkKind,
        selection: str | None = None,
        environment: str = "local",
        revision: str = "unversioned",
    ) -> RunPreview:
        if not environment or not environment.replace("-", "_").replace(".", "_").isalnum():
            raise ValueError("environment must be a controlled label")
        if not revision or len(revision) > 255 or any(char in revision for char in "\r\n\x00"):
            raise ValueError("revision is invalid")
        runner_config = self._framework_config(framework)
        adapter = self.adapters[framework]
        plan = adapter.plan(
            run_id="preview-run",
            project_root=self.project_root,
            config=runner_config,
            selection=selection,
        )
        scope_payload = {
            "framework": framework,
            "selection": selection,
            "command_argv": plan.argv,
            "working_directory": self.project_root.as_posix(),
            "timeout_seconds": plan.timeout_seconds,
            "environment": environment,
            "revision": revision,
            "environment_names": plan.environment_names,
        }
        scope_id = hashlib.sha256(
            json.dumps(scope_payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return RunPreview(
            scope_id=scope_id,
            framework=framework,
            selection=selection,
            command_argv=plan.argv,
            working_directory=self.project_root.as_posix(),
            timeout_seconds=plan.timeout_seconds,
            environment=environment,
            revision=revision,
            runner_available=adapter.detect(self.project_root, runner_config),
        )

    def execute(
        self,
        *,
        framework: FrameworkKind,
        confirmed_scope_id: str,
        confirmed: bool,
        selection: str | None = None,
        environment: str = "local",
        revision: str = "unversioned",
        trigger: TriggerKind = TriggerKind.MANUAL,
        work_item_id: str | None = None,
        run_id: str | None = None,
    ) -> tuple[TestRun, Path]:
        preview = self.preview(
            framework=framework,
            selection=selection,
            environment=environment,
            revision=revision,
        )
        if not confirmed or confirmed_scope_id != preview.scope_id:
            raise ValueError("exact run scope was not explicitly confirmed")
        config = load_config(self.project_root / "qa-auto.yaml")
        runner_config = self._framework_config(framework)
        adapter = self.adapters[framework]
        resolved_run_id = run_id or f"run-{uuid.uuid4()}"
        correlation = RunCorrelation(
            pingcode_project_id=config.pingcode.project_id,
            pingcode_library_id=config.pingcode.test_library_id,
            pingcode_work_item_id=work_item_id,
        )
        queued = TestRun(
            run_id=resolved_run_id,
            project_id=config.project.name,
            revision=revision,
            environment=environment,
            runner=RunnerInfo(framework=framework, command_summary=preview.command_argv),
            trigger=RunTrigger(kind=trigger),
            correlation=correlation,
        )
        existing = self.database.get_test_run(resolved_run_id)
        if existing is not None and existing[0].status is RunStatus.RUNNING:
            raise ValueError("run_id is already active and cannot be executed twice")
        self.database.record_test_run(queued)
        if existing is not None:
            if existing[0].status not in {
                RunStatus.QUEUED,
                RunStatus.RUNNING,
            }:
                report = Path(existing[1]) if existing[1] else self._report_path(resolved_run_id)
                return existing[0], report
        running = queued.transition(RunStatus.RUNNING)
        self.database.record_test_run(running)
        self.database.audit(
            trace_id=preview.scope_id,
            actor="local_tester",
            action="execute_test_run",
            resource=resolved_run_id,
            outcome="started",
        )

        execution_log = ""
        cases: tuple[CaseResult, ...] = ()
        status = RunStatus.ERROR
        failure_summary: str | None = None
        plan = None
        try:
            plan = adapter.plan(
                run_id=resolved_run_id,
                project_root=self.project_root,
                config=runner_config,
                selection=selection,
            )
            execution = adapter.execute(plan)
            execution_log = execution.output
            failure_summary = execution.error_summary
            try:
                collected = adapter.collect(plan, execution)
                cases = collected.cases
            except (OSError, ValueError) as exc:
                failure_summary = redact_text(f"{type(exc).__name__}: {exc}")
            status = self._status(execution.outcome, execution.exit_code, cases)
        except (OSError, ValueError) as exc:
            failure_summary = redact_text(f"{type(exc).__name__}: {exc}")

        if not cases:
            cases = (
                CaseResult(
                    local_case_id=f"qa-auto-runner-{resolved_run_id}",
                    name="QA Auto runner",
                    status=CaseStatus.ERROR,
                    failure_summary=failure_summary or "runner produced no JUnit test cases",
                ),
            )
        if failure_summary is None:
            failure_summary = next(
                (
                    item.failure_summary
                    for item in cases
                    if item.status in {CaseStatus.FAILED, CaseStatus.ERROR}
                ),
                None,
            )

        artifacts: tuple[Artifact, ...] = ()
        if plan is not None:
            try:
                artifacts = ArtifactCollector(self.project_root).collect(
                    resolved_run_id, plan.artifact_sources
                )
            except OSError as exc:
                failure_summary = failure_summary or redact_text(f"artifact collection: {exc}")
        final = running.with_results(
            status=status,
            case_results=cases,
            artifacts=artifacts,
            failure_summary=failure_summary,
        )
        self.database.record_test_run(final)
        report_path = ReportWriter(self.project_root).write(final, execution_log)
        self.database.record_test_run(final, report_path=report_path.as_posix())
        self.database.audit(
            trace_id=preview.scope_id,
            actor="local_tester",
            action="execute_test_run",
            resource=resolved_run_id,
            outcome=final.status.value,
        )
        return final, report_path

    @staticmethod
    def _status(
        outcome: ExecutionOutcome,
        exit_code: int | None,
        cases: tuple[CaseResult, ...],
    ) -> RunStatus:
        if outcome is ExecutionOutcome.TIMED_OUT:
            return RunStatus.TIMED_OUT
        if outcome is ExecutionOutcome.CANCELLED:
            return RunStatus.CANCELLED
        if outcome is ExecutionOutcome.RUNNER_ERROR:
            return RunStatus.ERROR
        if any(item.status is CaseStatus.ERROR for item in cases):
            return RunStatus.ERROR
        if any(item.status is CaseStatus.FAILED for item in cases):
            return RunStatus.FAILED
        if not cases or exit_code not in {0, None}:
            return RunStatus.ERROR
        if all(item.status is CaseStatus.SKIPPED for item in cases):
            return RunStatus.SKIPPED
        return RunStatus.PASSED

    def cancel(self, run_id: str, *, confirmed_run_id: str) -> bool:
        if run_id != confirmed_run_id:
            raise ValueError("cancellation requires exact run_id confirmation")
        stored = self.database.get_test_run(run_id)
        if stored is None or stored[0].status is not RunStatus.RUNNING:
            return False
        cancelled = any(adapter.cancel(run_id) for adapter in self.adapters.values())
        self.database.audit(
            trace_id=f"cancel-{run_id}",
            actor="local_tester",
            action="cancel_test_run",
            resource=run_id,
            outcome="signal_sent" if cancelled else "not_running",
        )
        return cancelled

    def get(self, run_id: str) -> dict[str, object]:
        stored = self.database.get_test_run(run_id)
        if stored is None:
            raise ValueError("test run not found")
        run, report_path = stored
        publish = self.database.get_run_publish(run_id, "pingcode_testhub")
        regression_publish = None
        if run.correlation.pingcode_work_item_id is not None:
            regression_publish = self.database.get_run_publish(
                run_id,
                f"pingcode_bug:{run.correlation.pingcode_work_item_id}",
            )
        return {
            "run": run.model_dump(mode="json"),
            "report_path": report_path,
            "pingcode_publish": publish,
            "pingcode_regression_publish": regression_publish,
            "read_only": True,
        }

    def _report_path(self, run_id: str) -> Path:
        return self.project_root / ".qa-auto" / "runs" / run_id
