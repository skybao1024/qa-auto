from __future__ import annotations

import asyncio
import base64
import binascii
import copy
import hashlib
import json
import os
import re
import secrets
import struct
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Literal, Protocol, cast
from urllib.parse import urlsplit, urlunsplit

from PIL import Image, ImageOps
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from qa_auto.config_v2 import effective_origin
from qa_auto.runtime import RuntimeContext
from qa_auto.security.redaction import redact_text
from qa_auto.web.planning import (
    WebExecutionSurface,
    WebRunPlanningError,
    WebRunPlanningService,
)
from qa_auto.web.validation import CompiledWebPlan, WebAutomationError, WebAutomationService

MAX_RESULT_BYTES = 4_194_304
MAX_INTERACTIVE_SCREENSHOT_BYTES = 4_194_304
MAX_INTERACTIVE_SCREENSHOT_PIXELS = 40_000_000
MAX_CANCEL_PREVIEWS = 128
CANCEL_PREVIEW_LIFETIME = timedelta(minutes=15)
SAFE_RUN_ID = re.compile(r"^web-run-[A-Za-z0-9][A-Za-z0-9._-]{7,127}$")
SAFE_CODE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
SAFE_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
WebResultStatus = Literal["passed", "failed", "error", "skipped", "cancelled"]
WebRunState = Literal[
    "running",
    "cancelling",
    "passed",
    "failed",
    "error",
    "skipped",
    "cancelled",
]
ExecutionErrorCode = Literal[
    "AUTHORIZATION_REQUIRED",
    "SCOPE_MISMATCH",
    "ORIGIN_DENIED",
    "RISK_DENIED",
    "BROWSER_UNAVAILABLE",
    "RUN_IN_PROGRESS",
    "RUN_NOT_FOUND",
    "RUN_NOT_CANCELLABLE",
    "CANCEL_FAILED",
    "VALIDATION_FAILED",
    "REPORT_INCOMPLETE",
]


class WebRunExecutionError(ValueError):
    def __init__(self, code: ExecutionErrorCode, message: str, *, recovery: str) -> None:
        super().__init__(f"{code}: {message} Recovery: {recovery}")
        self.code = code
        self.message = message
        self.recovery = recovery


class _FrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class WebStepExecutionResult(_FrozenModel):
    step_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
    status: WebResultStatus
    duration_ms: int = Field(ge=0)
    error_code: str | None = None
    message: str | None = Field(default=None, max_length=2_000)
    current_url: str | None = Field(default=None, max_length=2_048)
    evidence: tuple[str, ...] = ()

    @field_validator("error_code")
    @classmethod
    def safe_error_code(cls, value: str | None) -> str | None:
        if value is not None and SAFE_CODE.fullmatch(value) is None:
            raise ValueError("step error_code must be a stable non-secret code")
        return value

    @field_validator("message")
    @classmethod
    def redact_message(cls, value: str | None) -> str | None:
        return redact_text(value) if value is not None else None

    @field_validator("current_url")
    @classmethod
    def strip_url_secrets(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parts = urlsplit(value)
        if (
            parts.scheme not in {"http", "https"}
            or parts.hostname is None
            or parts.username is not None
            or parts.password is not None
        ):
            raise ValueError("current_url must be a safe HTTP URL")
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))

    @field_validator("evidence")
    @classmethod
    def safe_evidence_paths(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) != len(set(value)):
            raise ValueError("evidence paths must be unique")
        for item in value:
            path = PurePosixPath(item)
            if (
                "\\" in item
                or path.is_absolute()
                or len(path.parts) < 2
                or path.parts[0] != "evidence"
                or any(part in {"", ".", ".."} for part in path.parts)
            ):
                raise ValueError("evidence paths must stay under the run evidence directory")
        return value


class WebCaseExecutionResult(_FrozenModel):
    case_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{2,127}$")
    status: WebResultStatus
    duration_ms: int = Field(ge=0)
    steps: tuple[WebStepExecutionResult, ...]

    @model_validator(mode="after")
    def preserve_step_truth(self) -> WebCaseExecutionResult:
        if len({step.step_id for step in self.steps}) != len(self.steps):
            raise ValueError("step results must have unique IDs")
        statuses = {step.status for step in self.steps}
        if "error" in statuses and self.status != "error":
            raise ValueError("a case containing an error step must remain error")
        if "failed" in statuses and self.status not in {"failed", "error"}:
            raise ValueError("a case containing a failed step must remain failed or error")
        if "cancelled" in statuses and self.status not in {"cancelled", "error"}:
            raise ValueError("a case containing a cancelled step must remain cancelled or error")
        return self


class WebExecutionOutcome(_FrozenModel):
    status: WebResultStatus
    started_at: datetime
    finished_at: datetime
    cases: tuple[WebCaseExecutionResult, ...] = Field(min_length=1)
    error_code: str | None = None

    @field_validator("error_code")
    @classmethod
    def safe_error_code(cls, value: str | None) -> str | None:
        if value is not None and SAFE_CODE.fullmatch(value) is None:
            raise ValueError("run error_code must be a stable non-secret code")
        return value

    @model_validator(mode="after")
    def preserve_case_truth(self) -> WebExecutionOutcome:
        if self.finished_at < self.started_at:
            raise ValueError("finished_at cannot precede started_at")
        if len({case.case_id for case in self.cases}) != len(self.cases):
            raise ValueError("case results must have unique IDs")
        statuses = {case.status for case in self.cases}
        expected: WebResultStatus
        if "error" in statuses:
            expected = "error"
        elif "failed" in statuses:
            expected = "failed"
        elif "cancelled" in statuses:
            expected = "cancelled"
        elif statuses == {"skipped"}:
            expected = "skipped"
        else:
            expected = "passed"
        if self.status != expected:
            raise ValueError("run status must preserve the raw case-result truth")
        return self


class ChromiumExecutor(Protocol):
    @property
    def available(self) -> bool: ...

    async def execute(
        self,
        run_id: str,
        plans: tuple[CompiledWebPlan, ...],
        run_dir: Path,
    ) -> WebExecutionOutcome: ...

    async def cancel(self, run_id: str) -> bool: ...


class UnavailableChromiumExecutor:
    @property
    def available(self) -> bool:
        return False

    async def execute(
        self,
        run_id: str,
        plans: tuple[CompiledWebPlan, ...],
        run_dir: Path,
    ) -> WebExecutionOutcome:
        del run_id, plans, run_dir
        raise WebRunExecutionError(
            "BROWSER_UNAVAILABLE",
            "the fixed Chromium runtime is not installed in this plugin package",
            recovery="install and verify the approved Chromium runtime before execution",
        )

    async def cancel(self, run_id: str) -> bool:
        del run_id
        return False


@dataclass(frozen=True)
class _InteractiveFailureScreenshot:
    case_id: str
    step_id: str
    content: bytes
    checksum: str


def _decode_interactive_failure_screenshot(
    value: object,
    *,
    case_id: str,
    step_id: str,
) -> _InteractiveFailureScreenshot:
    if not isinstance(value, Mapping) or set(value) != {"mime_type", "data_base64"}:
        raise WebRunExecutionError(
            "VALIDATION_FAILED",
            "a visible Browser failure screenshot has an invalid envelope",
            recovery="pass the exact PNG or JPEG screenshot envelope from the active Browser tab",
        )
    if value.get("mime_type") not in {"image/png", "image/jpeg"} or not isinstance(
        value.get("data_base64"), str
    ):
        raise WebRunExecutionError(
            "VALIDATION_FAILED",
            "a visible Browser failure screenshot is not a supported PNG or JPEG image",
            recovery="capture the failed page again from the active Browser tab",
        )
    encoded = cast(str, value["data_base64"])
    if len(encoded) > ((MAX_INTERACTIVE_SCREENSHOT_BYTES + 2) // 3) * 4 + 4:
        raise WebRunExecutionError(
            "VALIDATION_FAILED",
            "a visible Browser failure screenshot exceeds the evidence size limit",
            recovery="capture the current viewport rather than an unbounded full-page image",
        )
    try:
        content = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise WebRunExecutionError(
            "VALIDATION_FAILED",
            "a visible Browser failure screenshot is not valid base64",
            recovery="capture the failed page again from the active Browser tab",
        ) from exc
    if len(content) > MAX_INTERACTIVE_SCREENSHOT_BYTES or len(content) < 24:
        raise WebRunExecutionError(
            "VALIDATION_FAILED",
            "a visible Browser failure screenshot has an unsafe size",
            recovery="capture one bounded current-viewport PNG or JPEG screenshot",
        )
    if content[:8] != b"\x89PNG\r\n\x1a\n" or content[12:16] != b"IHDR":
        if not content.startswith(b"\xff\xd8\xff"):
            raise WebRunExecutionError(
                "VALIDATION_FAILED",
                "a visible Browser failure screenshot has an invalid image signature",
                recovery="capture the failed page again from the active Browser tab",
            )
        try:
            with Image.open(BytesIO(content)) as image:
                if image.format != "JPEG":
                    raise ValueError("unexpected image format")
                width, height = image.size
                if (
                    width < 1
                    or height < 1
                    or width > 16_384
                    or height > 16_384
                    or width * height > MAX_INTERACTIVE_SCREENSHOT_PIXELS
                ):
                    raise ValueError("unsafe image dimensions")
                normalized = ImageOps.exif_transpose(image).convert("RGB")
                output = BytesIO()
                normalized.save(output, format="PNG", optimize=True)
                content = output.getvalue()
        except (Image.DecompressionBombError, OSError, ValueError) as exc:
            raise WebRunExecutionError(
                "VALIDATION_FAILED",
                "a visible Browser JPEG screenshot could not be converted safely",
                recovery="capture the failed page again from the active Browser tab",
            ) from exc
        if len(content) > MAX_INTERACTIVE_SCREENSHOT_BYTES:
            raise WebRunExecutionError(
                "VALIDATION_FAILED",
                "the converted PNG screenshot exceeds the evidence size limit",
                recovery="capture the current viewport rather than a full-page image",
            )
    if content[:8] != b"\x89PNG\r\n\x1a\n" or content[12:16] != b"IHDR":
        raise WebRunExecutionError(
            "VALIDATION_FAILED",
            "a visible Browser failure screenshot has an invalid PNG signature",
            recovery="capture the failed page again from the active Browser tab",
        )
    width, height = struct.unpack(">II", content[16:24])
    if (
        width < 1
        or height < 1
        or width > 16_384
        or height > 16_384
        or width * height > MAX_INTERACTIVE_SCREENSHOT_PIXELS
    ):
        raise WebRunExecutionError(
            "VALIDATION_FAILED",
            "a visible Browser failure screenshot has unsafe dimensions",
            recovery="capture the current viewport at its existing dimensions",
        )
    return _InteractiveFailureScreenshot(
        case_id=case_id,
        step_id=step_id,
        content=content,
        checksum=hashlib.sha256(content).hexdigest(),
    )


def _prepare_interactive_observation(
    value: dict[str, object],
) -> tuple[WebExecutionOutcome, tuple[_InteractiveFailureScreenshot, ...]]:
    candidate = copy.deepcopy(value)
    cases = candidate.get("cases")
    if not isinstance(cases, list):
        raise WebRunExecutionError(
            "VALIDATION_FAILED",
            "the visible Codex Browser observations are incomplete or invalid",
            recovery="record the exact ordered case and step outcomes",
        )
    screenshots: list[_InteractiveFailureScreenshot] = []
    for raw_case in cases:
        if not isinstance(raw_case, dict) or not isinstance(raw_case.get("case_id"), str):
            raise WebRunExecutionError(
                "VALIDATION_FAILED",
                "the visible Codex Browser observations are incomplete or invalid",
                recovery="record the exact ordered case and step outcomes",
            )
        raw_steps = raw_case.get("steps")
        if not isinstance(raw_steps, list):
            raise WebRunExecutionError(
                "VALIDATION_FAILED",
                "the visible Codex Browser observations are incomplete or invalid",
                recovery="record the exact ordered case and step outcomes",
            )
        for raw_step in raw_steps:
            if not isinstance(raw_step, dict) or not isinstance(raw_step.get("step_id"), str):
                raise WebRunExecutionError(
                    "VALIDATION_FAILED",
                    "the visible Codex Browser observations are incomplete or invalid",
                    recovery="record the exact ordered case and step outcomes",
                )
            screenshot = raw_step.pop("failure_screenshot", None)
            if screenshot is None:
                continue
            if raw_step.get("status") not in {"failed", "error"}:
                raise WebRunExecutionError(
                    "VALIDATION_FAILED",
                    "visible Browser screenshots may be recorded only for failed or error steps",
                    recovery="remove non-failure screenshots from the terminal observation",
                )
            if raw_step.get("evidence") not in (None, (), []):
                raise WebRunExecutionError(
                    "VALIDATION_FAILED",
                    "visible Browser observations cannot claim unmanaged evidence files",
                    recovery="pass only the PNG captured from the active Browser tab",
                )
            screenshots.append(
                _decode_interactive_failure_screenshot(
                    screenshot,
                    case_id=cast(str, raw_case["case_id"]),
                    step_id=cast(str, raw_step["step_id"]),
                )
            )
    try:
        outcome = WebExecutionOutcome.model_validate(candidate)
    except ValidationError as exc:
        raise WebRunExecutionError(
            "VALIDATION_FAILED",
            "the visible Codex Browser observations are incomplete or invalid",
            recovery="record the exact ordered case and step outcomes",
        ) from exc
    return outcome, tuple(screenshots)


def _write_evidence(path: Path, content: bytes) -> None:
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        with temporary.open("xb") as stream:
            os.chmod(temporary, 0o600)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except OSError as exc:
        temporary.unlink(missing_ok=True)
        raise WebRunExecutionError(
            "REPORT_INCOMPLETE",
            "the visible Browser failure screenshot could not be stored safely",
            recovery="repair the workspace run directory and rerun the exact scope",
        ) from exc


def _persist_interactive_screenshots(
    outcome: WebExecutionOutcome,
    screenshots: tuple[_InteractiveFailureScreenshot, ...],
    run_dir: Path,
) -> WebExecutionOutcome:
    if not screenshots:
        return outcome
    by_step = {(item.case_id, item.step_id): item for item in screenshots}
    if len(by_step) != len(screenshots):
        raise WebRunExecutionError(
            "VALIDATION_FAILED",
            "the visible Browser observation contains duplicate failure screenshots",
            recovery="capture at most one screenshot for each failed or error step",
        )
    evidence_root = run_dir / "evidence"
    updated_cases: list[WebCaseExecutionResult] = []
    for case in outcome.cases:
        updated_steps: list[WebStepExecutionResult] = []
        for step in case.steps:
            screenshot = by_step.pop((case.case_id, step.step_id), None)
            if screenshot is None:
                updated_steps.append(step)
                continue
            filename = (
                f"failure-{case.case_id[:48]}-{step.step_id[:48]}-{screenshot.checksum[:16]}.png"
            )
            _write_evidence(evidence_root / filename, screenshot.content)
            updated_steps.append(step.model_copy(update={"evidence": (f"evidence/{filename}",)}))
        updated_cases.append(case.model_copy(update={"steps": tuple(updated_steps)}))
    if by_step:
        raise WebRunExecutionError(
            "REPORT_INCOMPLETE",
            "a failure screenshot no longer maps to the exact observed run step",
            recovery="rerun the unchanged exact scope and capture the current failed step",
        )
    return outcome.model_copy(update={"cases": tuple(updated_cases)})


@dataclass
class _ActiveRun:
    operation_id: str
    run_id: str
    run_dir: Path
    executor: ChromiumExecutor
    cancel_requested: bool = False


@dataclass(frozen=True)
class _CancelPreview:
    preview_id: str
    scope_digest: str
    run_id: str
    operation_id: str
    expires_at: datetime


@dataclass(frozen=True)
class LoadedWebRunResult:
    run_dir: Path
    raw_path: Path
    raw: dict[str, object]
    outcome: WebExecutionOutcome
    totals: dict[str, int]


_ACTIVE_RUNS: dict[tuple[str, str], _ActiveRun] = {}
_CANCEL_PREVIEWS: OrderedDict[tuple[str, str], _CancelPreview] = OrderedDict()


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _digest(value: object) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _write_json(path: Path, value: object) -> None:
    payload = (
        json.dumps(
            value,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        ).encode("utf-8")
        + b"\n"
    )
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(temporary, flags, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _read_json(path: Path) -> object:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_RESULT_BYTES:
        raise WebRunExecutionError(
            "REPORT_INCOMPLETE",
            "the local Web run result is missing or unsafe",
            recovery="repair or rerun the exact local Web scope",
        )
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise WebRunExecutionError(
            "REPORT_INCOMPLETE",
            "the local Web run result cannot be read safely",
            recovery="repair or rerun the exact local Web scope",
        ) from exc


def _default_run_id() -> str:
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    return f"web-run-{timestamp}-{secrets.token_hex(6)}"


def _parse_authorization_expiry(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise WebRunExecutionError(
            "AUTHORIZATION_REQUIRED",
            "the bounded authorization expiry is invalid",
            recovery="provide a current timezone-aware authorization expiry",
        ) from exc
    if parsed.tzinfo is None:
        raise WebRunExecutionError(
            "AUTHORIZATION_REQUIRED",
            "the bounded authorization expiry lacks a timezone",
            recovery="provide a current timezone-aware authorization expiry",
        )
    return parsed.astimezone(UTC)


def _totals(outcome: WebExecutionOutcome) -> dict[str, int]:
    result = {
        "total": len(outcome.cases),
        "passed": 0,
        "failed": 0,
        "error": 0,
        "skipped": 0,
        "cancelled": 0,
    }
    for case in outcome.cases:
        result[case.status] += 1
    return result


def _terminal_outcome(
    plans: tuple[CompiledWebPlan, ...],
    *,
    status: Literal["error", "cancelled"],
    error_code: str,
    started_at: datetime,
    finished_at: datetime,
) -> WebExecutionOutcome:
    return WebExecutionOutcome(
        status=status,
        started_at=started_at,
        finished_at=finished_at,
        cases=tuple(
            WebCaseExecutionResult(
                case_id=plan.case_id,
                status=status,
                duration_ms=0,
                steps=(),
            )
            for plan in plans
        ),
        error_code=error_code,
    )


def _safe_run_reference(run_id: str, name: str) -> str:
    return f"qa-tests/runs/{run_id}/{name}"


class WebRunExecutionService:
    def __init__(
        self,
        context: RuntimeContext,
        *,
        executor: ChromiumExecutor | None = None,
        clock: Callable[[], datetime] | None = None,
        run_id_factory: Callable[[], str] | None = None,
    ) -> None:
        self.context = context
        if executor is None:
            from qa_auto.web.playwright_executor import PlaywrightChromiumExecutor

            executor = PlaywrightChromiumExecutor(context)
        self.executor = executor
        self.clock = clock or (lambda: datetime.now(UTC))
        self.run_id_factory = run_id_factory or _default_run_id
        self.planning = WebRunPlanningService(context, clock=self.clock)
        self.automations = WebAutomationService(context)

    def _runs_root(self) -> Path:
        root = self.context.workspace_root / "qa-tests" / "runs"
        if root.is_symlink() or not root.is_dir():
            raise WebRunExecutionError(
                "VALIDATION_FAILED",
                "the configured local runs directory is missing or unsafe",
                recovery="repair the initialized QA Auto v2 workspace",
            )
        return root

    def _run_dir(self, run_id: str, *, must_exist: bool) -> Path:
        if SAFE_RUN_ID.fullmatch(run_id) is None:
            raise WebRunExecutionError(
                "VALIDATION_FAILED",
                "run_id is not a stable Web run identifier",
                recovery="use an exact run ID returned by execute_web_run",
            )
        path = self._runs_root() / run_id
        if must_exist:
            try:
                resolved = path.resolve(strict=True)
            except (OSError, RuntimeError) as exc:
                raise WebRunExecutionError(
                    "RUN_NOT_FOUND",
                    "the selected local Web run does not exist",
                    recovery="select an existing run from this workspace",
                ) from exc
            if (
                path.is_symlink()
                or not resolved.is_dir()
                or not resolved.is_relative_to(self.context.workspace_root)
            ):
                raise WebRunExecutionError(
                    "VALIDATION_FAILED",
                    "the selected Web run directory is unsafe",
                    recovery="remove the unsafe run asset and retry",
                )
            return resolved
        if os.path.lexists(path):
            raise WebRunExecutionError(
                "RUN_IN_PROGRESS",
                "the generated Web run ID already exists",
                recovery="generate a fresh exact run operation",
            )
        return path

    def _compiled_plans(self, scope: dict[str, object]) -> tuple[CompiledWebPlan, ...]:
        raw_cases = scope.get("cases")
        if not isinstance(raw_cases, list):
            raise WebRunExecutionError(
                "SCOPE_MISMATCH",
                "the verified Web preview no longer contains an exact case scope",
                recovery="generate a fresh preview",
            )
        plans: list[CompiledWebPlan] = []
        try:
            for item in raw_cases:
                if not isinstance(item, dict) or not isinstance(item.get("automation_ref"), str):
                    raise TypeError
                plans.append(self.automations.compile(item["automation_ref"]))
        except (TypeError, WebAutomationError) as exc:
            raise WebRunExecutionError(
                "SCOPE_MISMATCH",
                "a verified Web automation asset could not be recompiled",
                recovery="repair the asset and generate a fresh preview",
            ) from exc
        environment = scope.get("environment")
        origins = scope.get("origins")
        if not isinstance(environment, str) or not isinstance(origins, list):
            raise WebRunExecutionError(
                "SCOPE_MISMATCH",
                "the verified Web environment scope is invalid",
                recovery="generate a fresh preview",
            )
        if any(
            plan.environment != environment or list(plan.allowed_origins) != origins
            for plan in plans
        ):
            raise WebRunExecutionError(
                "ORIGIN_DENIED",
                "compiled Web automation escaped the verified environment or Origins",
                recovery="repair the automation and generate a fresh preview",
            )
        return tuple(plans)

    def _validate_outcome(
        self,
        outcome: WebExecutionOutcome,
        plans: tuple[CompiledWebPlan, ...],
    ) -> WebExecutionOutcome:
        if [case.case_id for case in outcome.cases] != [plan.case_id for plan in plans]:
            raise WebRunExecutionError(
                "REPORT_INCOMPLETE",
                "the browser execution omitted, added, or reordered case results",
                recovery="repair the execution result and rerun the exact scope",
            )
        allowed_origins = {origin for plan in plans for origin in plan.allowed_origins}
        plans_by_case = {plan.case_id: plan for plan in plans}
        for case in outcome.cases:
            expected_steps = [item.step_id for item in plans_by_case[case.case_id].instructions]
            observed_steps = [step.step_id for step in case.steps]
            if observed_steps != expected_steps[: len(observed_steps)]:
                raise WebRunExecutionError(
                    "REPORT_INCOMPLETE",
                    "the browser execution reported steps outside the exact ordered plan",
                    recovery="rerun the unchanged exact scope",
                )
            if case.status == "passed" and observed_steps != expected_steps:
                raise WebRunExecutionError(
                    "REPORT_INCOMPLETE",
                    "a passed browser case did not report every exact planned step",
                    recovery="complete the exact case or preserve its non-passing status",
                )
            if case.status in {"failed", "error"} and (
                not case.steps or case.steps[-1].status != case.status
            ):
                raise WebRunExecutionError(
                    "REPORT_INCOMPLETE",
                    "a failed or error browser case lacks its terminal step truth",
                    recovery="record the exact terminal step without rewriting its status",
                )
            for step in case.steps:
                if step.current_url is None:
                    continue
                if effective_origin(step.current_url) not in allowed_origins:
                    raise WebRunExecutionError(
                        "ORIGIN_DENIED",
                        "the browser execution reported a URL outside the exact Origin scope",
                        recovery="stop the run and repair the environment or automation",
                    )
        return outcome

    async def execute(
        self,
        *,
        preview_id: str,
        scope_digest: str,
        confirmed: bool,
        authorization_expires_at: str | None = None,
        execution_surface: WebExecutionSurface | None = None,
        observed_outcome: dict[str, object] | None = None,
    ) -> dict[str, object]:
        if not confirmed:
            raise WebRunExecutionError(
                "AUTHORIZATION_REQUIRED",
                "the exact Web run scope was not confirmed",
                recovery="review the business scope and explicitly authorize it",
            )
        try:
            preview = self.planning.verify_record(preview_id, scope_digest)
        except WebRunPlanningError as exc:
            raise WebRunExecutionError(
                "SCOPE_MISMATCH",
                "the exact Web run preview is stale or unavailable",
                recovery="generate and review a fresh preview",
            ) from exc
        now = self.clock().astimezone(UTC)
        authorization_expiry = _parse_authorization_expiry(authorization_expires_at)
        if authorization_expiry is not None and now > authorization_expiry:
            raise WebRunExecutionError(
                "AUTHORIZATION_REQUIRED",
                "the bounded Web run authorization has expired",
                recovery="review the current scope and authorize it again",
            )
        preview_surface = preview.scope.get("execution_surface", "managed_chromium")
        if preview_surface not in {"codex_in_app_browser", "managed_chromium"}:
            raise WebRunExecutionError(
                "SCOPE_MISMATCH",
                "the exact Web run preview has an invalid execution surface",
                recovery="generate a fresh preview",
            )
        resolved_surface = cast(WebExecutionSurface, preview_surface)
        if execution_surface is not None and execution_surface != resolved_surface:
            raise WebRunExecutionError(
                "SCOPE_MISMATCH",
                "the browser execution surface changed after preview",
                recovery="generate a fresh preview for the requested surface",
            )
        plans = self._compiled_plans(preview.scope)
        interactive_outcome: WebExecutionOutcome | None = None
        interactive_screenshots: tuple[_InteractiveFailureScreenshot, ...] = ()
        if resolved_surface == "codex_in_app_browser":
            if observed_outcome is None:
                raise WebRunExecutionError(
                    "VALIDATION_FAILED",
                    "the visible Codex Browser run has no terminal observations",
                    recovery="finish or cancel the visible run before recording its result",
                )
            interactive_outcome, interactive_screenshots = _prepare_interactive_observation(
                observed_outcome
            )
            if any(step.evidence for case in interactive_outcome.cases for step in case.steps):
                raise WebRunExecutionError(
                    "VALIDATION_FAILED",
                    "visible Browser observations cannot claim unmanaged evidence files",
                    recovery="keep Browser evidence in the task and record no local evidence path",
                )
            interactive_outcome = self._validate_outcome(interactive_outcome, plans)
        elif observed_outcome is not None:
            raise WebRunExecutionError(
                "VALIDATION_FAILED",
                "managed Chromium does not accept caller-supplied outcomes",
                recovery="let the managed runner preserve its own raw result truth",
            )
        elif not self.executor.available:
            raise WebRunExecutionError(
                "BROWSER_UNAVAILABLE",
                "the fixed Chromium runtime is not installed in this plugin package",
                recovery="install and verify the approved Chromium runtime before execution",
            )
        workspace_key = str(self.context.workspace_root)
        if any(key[0] == workspace_key for key in _ACTIVE_RUNS):
            raise WebRunExecutionError(
                "RUN_IN_PROGRESS",
                "this workspace already has an active serial Web run",
                recovery="wait for or cancel the active run before starting another",
            )
        run_id = self.run_id_factory()
        run_dir = self._run_dir(run_id, must_exist=False)
        operation_id = f"execute-{run_id}"
        run_dir.mkdir(mode=0o700)
        (run_dir / "evidence").mkdir(mode=0o700)
        if interactive_outcome is not None:
            interactive_outcome = _persist_interactive_screenshots(
                interactive_outcome,
                interactive_screenshots,
                run_dir,
            )
        _write_json(
            run_dir / "run-plan.json",
            {
                "schema": "qa-auto.run-plan/v2",
                "run_id": run_id,
                "operation_id": operation_id,
                "preview_id": preview.preview_id,
                "scope_digest": preview.scope_digest,
                "environment": preview.scope["environment"],
                "risk": preview.scope["risk"],
                "execution_surface": resolved_surface,
                "browser": preview.scope["browser"],
                "cases": preview.scope["cases"],
                "created_at": now.isoformat(),
            },
        )
        _write_json(
            run_dir / "run-state.json",
            {"run_id": run_id, "operation_id": operation_id, "status": "running"},
        )
        active = _ActiveRun(
            operation_id=operation_id,
            run_id=run_id,
            run_dir=run_dir,
            executor=self.executor,
        )
        key = (workspace_key, run_id)
        _ACTIVE_RUNS[key] = active
        execution_started = self.clock().astimezone(UTC)
        try:
            try:
                if interactive_outcome is not None:
                    outcome = interactive_outcome
                else:
                    outcome = await self.executor.execute(run_id, plans, run_dir)
                    outcome = self._validate_outcome(outcome, plans)
            except asyncio.CancelledError:
                outcome = _terminal_outcome(
                    plans,
                    status="cancelled",
                    error_code="RUN_CANCELLED",
                    started_at=execution_started,
                    finished_at=self.clock().astimezone(UTC),
                )
            except WebRunExecutionError as exc:
                outcome = _terminal_outcome(
                    plans,
                    status="error",
                    error_code=exc.code,
                    started_at=execution_started,
                    finished_at=self.clock().astimezone(UTC),
                )
            except Exception:
                outcome = _terminal_outcome(
                    plans,
                    status="error",
                    error_code="BROWSER_EXECUTION_ERROR",
                    started_at=execution_started,
                    finished_at=self.clock().astimezone(UTC),
                )
            raw_payload = {
                "schema": "qa-auto.raw-results/v2",
                "run_id": run_id,
                "operation_id": operation_id,
                "scope_digest": preview.scope_digest,
                "browser_engine": (
                    "codex_in_app_browser"
                    if resolved_surface == "codex_in_app_browser"
                    else "chromium"
                ),
                "execution_surface": resolved_surface,
                "status": outcome.status,
                "started_at": outcome.started_at.astimezone(UTC).isoformat(),
                "finished_at": outcome.finished_at.astimezone(UTC).isoformat(),
                "totals": _totals(outcome),
                "cases": [case.model_dump(mode="json") for case in outcome.cases],
                "error_code": outcome.error_code,
                "cancel_requested": active.cancel_requested,
                "pingcode_writes": 0,
            }
            _write_json(run_dir / "raw-results.json", raw_payload)
            _write_json(
                run_dir / "run-state.json",
                {"run_id": run_id, "operation_id": operation_id, "status": outcome.status},
            )
        finally:
            _ACTIVE_RUNS.pop(key, None)
        return {
            "operation_id": operation_id,
            "run_id": run_id,
            "scope_digest": preview.scope_digest,
            "status": outcome.status,
            "run_dir": _safe_run_reference(run_id, "").rstrip("/"),
        }

    def load_terminal_result(self, run_id: str) -> LoadedWebRunResult:
        run_dir = self._run_dir(run_id, must_exist=True)
        raw_path = run_dir / "raw-results.json"
        if not raw_path.exists():
            raise WebRunExecutionError(
                "REPORT_INCOMPLETE",
                "the Web run has no immutable terminal raw results",
                recovery="wait for the run to finish or rerun the exact scope",
            )
        raw = _read_json(raw_path)
        if not isinstance(raw, dict):
            raise WebRunExecutionError(
                "REPORT_INCOMPLETE",
                "the immutable raw result is not an object",
                recovery="repair or rerun the exact local Web scope",
            )
        execution_surface = raw.get("execution_surface", "managed_chromium")
        browser_engine = raw.get("browser_engine")
        if (
            raw.get("schema") != "qa-auto.raw-results/v2"
            or raw.get("run_id") != run_id
            or raw.get("operation_id") != f"execute-{run_id}"
            or not isinstance(raw.get("scope_digest"), str)
            or SAFE_DIGEST.fullmatch(str(raw["scope_digest"])) is None
            or execution_surface not in {"codex_in_app_browser", "managed_chromium"}
            or (execution_surface == "managed_chromium" and browser_engine != "chromium")
            or (
                execution_surface == "codex_in_app_browser"
                and browser_engine != "codex_in_app_browser"
            )
            or type(raw.get("pingcode_writes")) is not int
            or raw["pingcode_writes"] != 0
            or type(raw.get("cancel_requested")) is not bool
        ):
            raise WebRunExecutionError(
                "REPORT_INCOMPLETE",
                "the immutable raw result identity or safety metadata is invalid",
                recovery="repair or rerun the exact local Web scope",
            )
        status = raw.get("status")
        totals = raw.get("totals")
        try:
            outcome = WebExecutionOutcome.model_validate(
                {
                    "status": status,
                    "started_at": raw.get("started_at"),
                    "finished_at": raw.get("finished_at"),
                    "cases": raw.get("cases"),
                    "error_code": raw.get("error_code"),
                }
            )
        except ValidationError as exc:
            raise WebRunExecutionError(
                "REPORT_INCOMPLETE",
                "the immutable raw result does not preserve valid case truth",
                recovery="repair or rerun the exact local Web scope",
            ) from exc
        derived_totals = _totals(outcome)
        if totals != derived_totals:
            raise WebRunExecutionError(
                "REPORT_INCOMPLETE",
                "the immutable raw result totals do not match its case truth",
                recovery="repair or rerun the exact local Web scope",
            )
        return LoadedWebRunResult(
            run_dir=run_dir,
            raw_path=raw_path,
            raw=raw,
            outcome=outcome,
            totals=derived_totals,
        )

    def get(self, run_id: str) -> dict[str, object]:
        run_dir = self._run_dir(run_id, must_exist=True)
        key = (str(self.context.workspace_root), run_id)
        active = _ACTIVE_RUNS.get(key)
        raw_path = run_dir / "raw-results.json"
        if not raw_path.exists():
            if active is None:
                raise WebRunExecutionError(
                    "REPORT_INCOMPLETE",
                    "the Web run ended without immutable raw results",
                    recovery="inspect the local run and rerun the exact scope",
                )
            state: WebRunState = "cancelling" if active.cancel_requested else "running"
            return {
                "run_id": run_id,
                "status": state,
                "totals": {
                    "total": 0,
                    "passed": 0,
                    "failed": 0,
                    "error": 0,
                    "skipped": 0,
                    "cancelled": 0,
                },
                "raw_results": None,
                "reports": [],
                "evidence": [],
            }
        loaded = self.load_terminal_result(run_id)
        report_names = [
            name
            for name in ("report.json", "report.html", "junit.xml", "run.log")
            if (run_dir / name).is_file() and not (run_dir / name).is_symlink()
        ]
        evidence_root = run_dir / "evidence"
        evidence = (
            [
                path.relative_to(run_dir).as_posix()
                for path in sorted(evidence_root.rglob("*"))
                if path.is_file() and not path.is_symlink()
            ]
            if evidence_root.is_dir() and not evidence_root.is_symlink()
            else []
        )
        return {
            "run_id": run_id,
            "status": loaded.outcome.status,
            "totals": loaded.totals,
            "raw_results": _safe_run_reference(run_id, "raw-results.json"),
            "reports": [_safe_run_reference(run_id, name) for name in report_names],
            "evidence": [_safe_run_reference(run_id, item) for item in evidence],
        }

    def preview_cancel(self, run_id: str) -> dict[str, object]:
        self._run_dir(run_id, must_exist=True)
        key = (str(self.context.workspace_root), run_id)
        active = _ACTIVE_RUNS.get(key)
        if active is None:
            raise WebRunExecutionError(
                "RUN_NOT_CANCELLABLE",
                "the selected Web run is not active",
                recovery="select a currently running Web operation",
            )
        now = self.clock().astimezone(UTC)
        scope = {
            "operation": "cancel_web_run",
            "workspace_root": str(self.context.workspace_root),
            "run_id": run_id,
            "operation_id": active.operation_id,
            "created_at": now.isoformat(),
        }
        digest = _digest(scope)
        preview = _CancelPreview(
            preview_id=f"web-cancel-{digest}",
            scope_digest=f"sha256:{digest}",
            run_id=run_id,
            operation_id=active.operation_id,
            expires_at=now + CANCEL_PREVIEW_LIFETIME,
        )
        preview_key = (str(self.context.workspace_root), preview.preview_id)
        _CANCEL_PREVIEWS[preview_key] = preview
        _CANCEL_PREVIEWS.move_to_end(preview_key)
        while len(_CANCEL_PREVIEWS) > MAX_CANCEL_PREVIEWS:
            _CANCEL_PREVIEWS.popitem(last=False)
        return {
            "preview_id": preview.preview_id,
            "scope_digest": preview.scope_digest,
            "run_id": run_id,
            "cancellable": True,
            "operation_id": active.operation_id,
        }

    async def cancel(
        self,
        *,
        preview_id: str,
        scope_digest: str,
        confirmed: bool,
    ) -> dict[str, object]:
        if not confirmed:
            raise WebRunExecutionError(
                "AUTHORIZATION_REQUIRED",
                "the exact Web cancellation scope was not confirmed",
                recovery="confirm stopping the selected active run",
            )
        key = (str(self.context.workspace_root), preview_id)
        preview = _CANCEL_PREVIEWS.get(key)
        if (
            preview is None
            or preview.scope_digest != scope_digest
            or self.clock().astimezone(UTC) > preview.expires_at
        ):
            raise WebRunExecutionError(
                "SCOPE_MISMATCH",
                "the Web cancellation preview is missing, changed, or expired",
                recovery="generate a fresh cancellation preview",
            )
        active = _ACTIVE_RUNS.get((str(self.context.workspace_root), preview.run_id))
        if active is None or active.operation_id != preview.operation_id:
            raise WebRunExecutionError(
                "RUN_NOT_CANCELLABLE",
                "the selected Web run is no longer cancellable",
                recovery="inspect the final result or select another active run",
            )
        active.cancel_requested = True
        _write_json(
            active.run_dir / "run-state.json",
            {
                "run_id": active.run_id,
                "operation_id": active.operation_id,
                "status": "cancelling",
            },
        )
        if not await active.executor.cancel(active.run_id):
            active.cancel_requested = False
            if (str(self.context.workspace_root), active.run_id) in _ACTIVE_RUNS:
                _write_json(
                    active.run_dir / "run-state.json",
                    {
                        "run_id": active.run_id,
                        "operation_id": active.operation_id,
                        "status": "running",
                    },
                )
            raise WebRunExecutionError(
                "CANCEL_FAILED",
                "the fixed Chromium adapter did not accept the cancellation signal",
                recovery="inspect the active run and retry only if it remains cancellable",
            )
        return {
            "operation_id": f"cancel-{active.run_id}",
            "run_id": active.run_id,
            "status": "cancelling",
            "report_pending": True,
        }


def active_web_run_count(workspace_root: Path) -> int:
    root = str(workspace_root.resolve())
    return sum(1 for key in _ACTIVE_RUNS if key[0] == root)
