from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import threading
from abc import ABC, abstractmethod
from enum import StrEnum
from pathlib import Path
from typing import ClassVar

from pydantic import BaseModel, ConfigDict, Field

from qa_auto.config import FrameworkConfig
from qa_auto.domain.runs import CaseResult
from qa_auto.security.redaction import redact_text


class ExecutionOutcome(StrEnum):
    COMPLETED = "completed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    RUNNER_ERROR = "runner_error"


class RunnerPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, arbitrary_types_allowed=True)

    run_id: str
    framework: str
    project_root: Path
    argv: tuple[str, ...]
    timeout_seconds: int = Field(ge=1, le=86_400)
    result_path: Path
    artifact_sources: tuple[Path, ...] = ()
    environment_names: tuple[str, ...] = ()
    controlled_environment: dict[str, str] = Field(default_factory=dict)


class RunnerExecution(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    outcome: ExecutionOutcome
    exit_code: int | None = None
    output: str = ""
    error_summary: str | None = None


class CollectedResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    cases: tuple[CaseResult, ...]
    source_path: str | None = None


class TestRunnerAdapter(ABC):
    @abstractmethod
    def detect(self, project_root: Path, config: FrameworkConfig) -> bool: ...

    @abstractmethod
    def plan(
        self,
        *,
        run_id: str,
        project_root: Path,
        config: FrameworkConfig,
        selection: str | None,
    ) -> RunnerPlan: ...

    @abstractmethod
    def execute(self, plan: RunnerPlan) -> RunnerExecution: ...

    @abstractmethod
    def collect(self, plan: RunnerPlan, execution: RunnerExecution) -> CollectedResult: ...

    @abstractmethod
    def cancel(self, run_id: str) -> bool: ...


class ConfiguredProcessAdapter(TestRunnerAdapter):
    _processes: ClassVar[dict[str, subprocess.Popen[str]]] = {}
    _cancelled: ClassVar[set[str]] = set()
    _lock: ClassVar[threading.Lock] = threading.Lock()

    def __init__(self, framework: str) -> None:
        self.framework = framework

    def detect(self, project_root: Path, config: FrameworkConfig) -> bool:
        try:
            plan = self.plan(
                run_id="detection-run",
                project_root=project_root,
                config=config,
                selection=None,
            )
        except (OSError, ValueError):
            return False
        executable = plan.argv[0]
        if "/" in executable:
            candidate = (plan.project_root / executable).resolve()
            return candidate.is_file() and os.access(candidate, os.X_OK)
        return shutil.which(executable, path=os.environ.get("PATH", "")) is not None

    def plan(
        self,
        *,
        run_id: str,
        project_root: Path,
        config: FrameworkConfig,
        selection: str | None,
    ) -> RunnerPlan:
        root = project_root.expanduser().resolve()
        if not (root / "qa-auto.yaml").is_file():
            raise ValueError("runner working directory must be a QA Auto project root")
        if config.type != self.framework:
            raise ValueError("runner adapter and configured framework do not match")
        argv = shlex.split(config.command, posix=True)
        if selection is not None:
            try:
                argv.extend(config.selections[selection])
            except KeyError as exc:
                raise ValueError("selection is not an allowlisted qa-auto.yaml profile") from exc

        result_relative = Path(".qa-auto") / "results" / run_id / "junit.xml"
        argv = [argument.replace("{junit_path}", result_relative.as_posix()) for argument in argv]
        result_path = self._result_path(root, argv, result_relative)
        controlled_environment: dict[str, str] = {}
        if self.framework == "playwright":
            controlled_environment["PLAYWRIGHT_JUNIT_OUTPUT_NAME"] = result_relative.as_posix()
        sources: tuple[Path, ...] = (
            (root / "test-results").resolve(),
            (root / ".qa-auto" / "results" / run_id / "artifacts").resolve(),
        )
        return RunnerPlan(
            run_id=run_id,
            framework=self.framework,
            project_root=root,
            argv=tuple(argv),
            timeout_seconds=config.timeout_seconds,
            result_path=result_path,
            artifact_sources=sources,
            environment_names=tuple(config.environment_allowlist),
            controlled_environment=controlled_environment,
        )

    @staticmethod
    def _result_path(root: Path, argv: list[str], default: Path) -> Path:
        selected = default
        for index, argument in enumerate(argv):
            if argument.startswith("--junitxml="):
                selected = Path(argument.split("=", 1)[1])
            elif argument == "--junitxml" and index + 1 < len(argv):
                selected = Path(argv[index + 1])
        if selected.is_absolute() or ".." in selected.parts:
            raise ValueError("JUnit result path must stay inside the project root")
        resolved = (root / selected).resolve()
        if not resolved.is_relative_to(root):
            raise ValueError("JUnit result path escapes the project root")
        return resolved

    @staticmethod
    def _environment(plan: RunnerPlan) -> dict[str, str]:
        environment: dict[str, str] = {}
        for name in ("PATH", "LANG", "LC_ALL", "TMPDIR", "SYSTEMROOT"):
            if name in os.environ:
                environment[name] = os.environ[name]
        for name in plan.environment_names:
            if name in os.environ:
                environment[name] = os.environ[name]
        environment.update(plan.controlled_environment)
        environment["PYTHONUNBUFFERED"] = "1"
        return environment

    def execute(self, plan: RunnerPlan) -> RunnerExecution:
        if plan.project_root != plan.project_root.resolve():
            raise ValueError("runner project root must be fully resolved")
        plan.result_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            process = subprocess.Popen(  # noqa: S603 - argv is config-allowlisted and shell=False
                list(plan.argv),
                cwd=plan.project_root,
                env=self._environment(plan),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                shell=False,
                start_new_session=True,
            )
        except OSError as exc:
            return RunnerExecution(
                run_id=plan.run_id,
                outcome=ExecutionOutcome.RUNNER_ERROR,
                error_summary=redact_text(f"{type(exc).__name__}: {exc}"),
            )
        with self._lock:
            self._processes[plan.run_id] = process
        try:
            output, _ = process.communicate(timeout=plan.timeout_seconds)
            with self._lock:
                cancelled = plan.run_id in self._cancelled
            outcome = ExecutionOutcome.CANCELLED if cancelled else ExecutionOutcome.COMPLETED
            return RunnerExecution(
                run_id=plan.run_id,
                outcome=outcome,
                exit_code=process.returncode,
                output=redact_text(output or ""),
            )
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                output, _ = process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                output, _ = process.communicate()
            return RunnerExecution(
                run_id=plan.run_id,
                outcome=ExecutionOutcome.TIMED_OUT,
                exit_code=process.returncode,
                output=redact_text(output or ""),
                error_summary=f"runner exceeded the configured {plan.timeout_seconds}s timeout",
            )
        finally:
            with self._lock:
                self._processes.pop(plan.run_id, None)
                self._cancelled.discard(plan.run_id)

    def cancel(self, run_id: str) -> bool:
        with self._lock:
            process = self._processes.get(run_id)
            if process is None or process.poll() is not None:
                return False
            self._cancelled.add(run_id)
            process.terminate()
            return True
