from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Literal, Protocol, cast
from urllib.parse import urljoin

from playwright.async_api import (
    Browser,
    BrowserContext,
    Dialog,
    Download,
    Locator,
    Page,
    Request,
    Route,
    async_playwright,
    expect,
)
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from qa_auto.config_v2 import effective_origin, select_environment
from qa_auto.runtime import RuntimeContext
from qa_auto.web.execution import (
    ChromiumExecutor,
    WebCaseExecutionResult,
    WebExecutionOutcome,
    WebResultStatus,
    WebRunExecutionError,
    WebStepExecutionResult,
)
from qa_auto.web.validation import CompiledWebInstruction, CompiledWebPlan

SAFE_EVIDENCE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.png$")
StepFailureStatus = Literal["failed", "error"]
LocatorRole = Literal[
    "button",
    "checkbox",
    "combobox",
    "dialog",
    "heading",
    "link",
    "listbox",
    "menuitem",
    "radio",
    "row",
    "tab",
    "textbox",
]
LocatorWaitState = Literal["visible", "hidden", "attached", "detached"]
BrowserProbe = Callable[[], bool]
_BROWSER_INSTALL_TITLES = ("Chrome for Testing", "Chrome Headless Shell")
_BROWSER_EXECUTABLE_NAMES = frozenset(
    {
        "Google Chrome for Testing",
        "chrome",
        "chrome.exe",
        "chrome-headless-shell",
        "chrome-headless-shell.exe",
        "headless_shell",
        "headless_shell.exe",
    }
)


class WebValueResolver(Protocol):
    def resolve(self, source: Mapping[str, object]) -> str: ...


class LiteralWebValueResolver:
    """Resolve public literals and fail closed for unresolved local references."""

    def resolve(self, source: Mapping[str, object]) -> str:
        literal = source.get("literal")
        if isinstance(literal, str):
            return literal
        if isinstance(source.get("credential_alias"), str):
            raise _StepFailure(
                "CREDENTIAL_UNAVAILABLE",
                "the configured browser credential alias is not available to this run",
                status="error",
            )
        raise _StepFailure(
            "DATA_REFERENCE_UNAVAILABLE",
            "the requested test-data reference is not available to this run",
            status="error",
        )


class _StepFailure(RuntimeError):
    def __init__(self, code: str, message: str, *, status: StepFailureStatus) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class _SecurityEvents:
    def __init__(self) -> None:
        self.code: str | None = None
        self._tasks: set[asyncio.Task[object]] = set()

    def reject(self, code: str) -> None:
        if self.code is None:
            self.code = code

    def schedule(self, coroutine: Awaitable[object]) -> None:
        task = asyncio.ensure_future(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def settle(self, *, browser_effect_possible: bool = False) -> None:
        # Popup, dialog, and download events can arrive after the initiating DOM
        # operation resolves. Mutating actions receive a short bounded event
        # window; read-only assertions need only one event-loop turn.
        turns = 10 if browser_effect_possible else 1
        for _ in range(turns):
            await asyncio.sleep(0.01)
            if self._tasks:
                await asyncio.gather(*tuple(self._tasks), return_exceptions=True)
            if self.code is not None:
                break


def browser_runtime_ready() -> bool:
    environment = os.environ.copy()
    try:
        completed = subprocess.run(
            [sys.executable, "-m", "playwright", "install", "--dry-run"],
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
            env=environment,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if completed.returncode != 0:
        return False
    listing = f"{completed.stdout}\n{completed.stderr}"
    locations: dict[str, Path] = {}
    selected: str | None = None
    for raw_line in listing.splitlines():
        line = raw_line.strip()
        matched = next(
            (title for title in _BROWSER_INSTALL_TITLES if line.startswith(title)),
            None,
        )
        if matched is not None:
            selected = matched
            continue
        if selected is not None and line.startswith("Install location:"):
            locations[selected] = Path(line.split(":", 1)[1].strip())
            selected = None
    if set(locations) != set(_BROWSER_INSTALL_TITLES):
        return False
    try:
        return all(
            (root / "INSTALLATION_COMPLETE").is_file()
            and any(
                candidate.is_file()
                and candidate.name in _BROWSER_EXECUTABLE_NAMES
                and os.access(candidate, os.X_OK)
                for candidate in root.rglob("*")
            )
            for root in locations.values()
        )
    except OSError:
        return False


def _locator(page: Page, raw: object) -> Locator:
    if not isinstance(raw, Mapping):
        raise _StepFailure(
            "AUTOMATION_INVALID",
            "the compiled locator is unavailable",
            status="error",
        )
    strategy = raw.get("strategy")
    exact = bool(raw.get("exact", False))
    if strategy == "role":
        role = raw.get("role")
        name = raw.get("name")
        if isinstance(role, str) and isinstance(name, str):
            return page.get_by_role(cast(LocatorRole, role), name=name, exact=exact)
    value = raw.get("value")
    if strategy == "label" and isinstance(value, str):
        return page.get_by_label(value, exact=exact)
    if strategy == "placeholder" and isinstance(value, str):
        return page.get_by_placeholder(value, exact=exact)
    if strategy == "test_id" and isinstance(value, str):
        return page.get_by_test_id(value)
    if strategy == "css" and isinstance(value, str):
        return page.locator(value)
    raise _StepFailure(
        "AUTOMATION_INVALID",
        "the compiled locator does not match the frozen Web v1 vocabulary",
        status="error",
    )


async def _wait_for_url(
    page: Page,
    expected: str,
    match: object,
    timeout_ms: int,
) -> None:
    deadline = monotonic() + timeout_ms / 1000
    while monotonic() <= deadline:
        current = page.url
        if (match == "exact" and current == expected) or (
            match == "prefix" and current.startswith(expected)
        ):
            return
        await asyncio.sleep(0.05)
    raise _StepFailure(
        "EXPECTATION_FAILED",
        "the current page URL did not match the expected path",
        status="failed",
    )


async def _run_instruction(
    page: Page,
    instruction: CompiledWebInstruction,
    resolver: WebValueResolver,
    evidence_root: Path,
) -> tuple[str, ...]:
    operation = instruction.operation
    arguments = instruction.arguments
    timeout = instruction.timeout_ms
    evidence: list[str] = []
    if operation == "navigate":
        url = arguments.get("url")
        if not isinstance(url, str):
            raise _StepFailure("AUTOMATION_INVALID", "navigation URL is missing", status="error")
        await page.goto(url, timeout=timeout, wait_until="domcontentloaded")
    elif operation in {
        "click",
        "fill",
        "select",
        "check",
        "uncheck",
        "press",
        "wait_for",
        "expect_visible",
        "expect_hidden",
        "expect_text",
        "expect_value",
    }:
        locator = _locator(page, arguments.get("locator"))
        if operation == "click":
            await locator.click(timeout=timeout)
        elif operation == "fill":
            source = arguments.get("value")
            if not isinstance(source, Mapping):
                raise _StepFailure("AUTOMATION_INVALID", "fill value is missing", status="error")
            await locator.fill(resolver.resolve(source), timeout=timeout)
        elif operation == "select":
            source = arguments.get("value")
            if not isinstance(source, Mapping):
                raise _StepFailure("AUTOMATION_INVALID", "select value is missing", status="error")
            await locator.select_option(resolver.resolve(source), timeout=timeout)
        elif operation == "check":
            await locator.check(timeout=timeout)
        elif operation == "uncheck":
            await locator.uncheck(timeout=timeout)
        elif operation == "press":
            key = arguments.get("key")
            if not isinstance(key, str):
                raise _StepFailure("AUTOMATION_INVALID", "press key is missing", status="error")
            await locator.press(key, timeout=timeout)
        elif operation == "wait_for":
            state = arguments.get("state")
            if state not in {"visible", "hidden", "attached", "detached"}:
                raise _StepFailure("AUTOMATION_INVALID", "wait state is invalid", status="error")
            await locator.wait_for(state=cast(LocatorWaitState, state), timeout=timeout)
        elif operation == "expect_visible":
            await expect(locator).to_be_visible(timeout=timeout)
        elif operation == "expect_hidden":
            await expect(locator).to_be_hidden(timeout=timeout)
        elif operation == "expect_text":
            text = arguments.get("text")
            if not isinstance(text, str):
                raise _StepFailure("AUTOMATION_INVALID", "expected text is missing", status="error")
            if arguments.get("match") == "exact":
                await expect(locator).to_have_text(text, timeout=timeout)
            else:
                await expect(locator).to_contain_text(text, timeout=timeout)
        else:
            source = arguments.get("value")
            if not isinstance(source, Mapping):
                raise _StepFailure(
                    "AUTOMATION_INVALID",
                    "expected value is missing",
                    status="error",
                )
            value = resolver.resolve(source)
            if arguments.get("match") == "exact":
                await expect(locator).to_have_value(value, timeout=timeout)
            else:
                await expect(locator).to_have_value(re.compile(re.escape(value)), timeout=timeout)
    elif operation == "expect_url":
        url = arguments.get("url")
        if not isinstance(url, str):
            raise _StepFailure("AUTOMATION_INVALID", "expected URL is missing", status="error")
        await _wait_for_url(page, url, arguments.get("match"), timeout)
    elif operation == "screenshot":
        name = arguments.get("name")
        full_page = arguments.get("full_page")
        if (
            not isinstance(name, str)
            or SAFE_EVIDENCE_NAME.fullmatch(name) is None
            or not isinstance(full_page, bool)
        ):
            raise _StepFailure("AUTOMATION_INVALID", "screenshot target is invalid", status="error")
        relative = Path("evidence") / name
        await asyncio.wait_for(
            page.screenshot(path=evidence_root / name, full_page=full_page),
            timeout=timeout / 1000,
        )
        evidence.append(relative.as_posix())
    else:
        raise _StepFailure(
            "ACTION_FORBIDDEN",
            "the compiled action is outside the frozen Web v1 vocabulary",
            status="error",
        )
    return tuple(evidence)


class PlaywrightChromiumExecutor(ChromiumExecutor):
    def __init__(
        self,
        context: RuntimeContext,
        *,
        value_resolver: WebValueResolver | None = None,
        browser_probe: BrowserProbe | None = None,
    ) -> None:
        self.context = context
        self.value_resolver = value_resolver or LiteralWebValueResolver()
        self.browser_probe = browser_probe or browser_runtime_ready
        self._browsers: dict[str, Browser] = {}
        self._cancelled: set[str] = set()

    @property
    def available(self) -> bool:
        return self.browser_probe()

    async def _install_guards(
        self,
        context: BrowserContext,
        primary_page: Page,
        allowed_origins: frozenset[str],
        events: _SecurityEvents,
    ) -> None:
        async def route_request(route: Route, request: Request) -> None:
            try:
                if request.frame.page is not primary_page:
                    events.reject("NEW_PAGE_FORBIDDEN")
                    await route.abort("blockedbyclient")
                    return
            except PlaywrightError:
                pass
            if effective_origin(request.url) not in allowed_origins:
                events.reject("ORIGIN_DENIED")
                await route.abort("blockedbyclient")
                return
            try:
                response = await route.fetch(max_redirects=0)
            except PlaywrightError:
                with suppress(PlaywrightError):
                    await route.abort("failed")
                return
            location = response.headers.get("location")
            if (
                location is not None
                and 300 <= response.status < 400
                and effective_origin(urljoin(request.url, location)) not in allowed_origins
            ):
                events.reject("ORIGIN_DENIED")
                await route.abort("blockedbyclient")
                return
            with suppress(PlaywrightError):
                await route.fulfill(response=response)

        def reject_dialog(dialog: Dialog) -> None:
            events.reject("DIALOG_FORBIDDEN")
            events.schedule(dialog.dismiss())

        def reject_download(download: Download) -> None:
            events.reject("DOWNLOAD_FORBIDDEN")
            events.schedule(download.cancel())

        def reject_page(page: Page) -> None:
            events.reject("NEW_PAGE_FORBIDDEN")

            async def close_page() -> None:
                await asyncio.sleep(0.01)
                with suppress(PlaywrightError):
                    await page.close()

            events.schedule(close_page())

        await context.route("**/*", route_request)
        context.on("dialog", reject_dialog)
        context.on("download", reject_download)
        context.on("page", reject_page)

    async def _failure_screenshot(
        self,
        page: Page,
        evidence_root: Path,
        case_id: str,
        step_id: str,
    ) -> tuple[str, ...]:
        name = f"{case_id}-{step_id}-failure.png"
        try:
            await page.screenshot(path=evidence_root / name, full_page=True, timeout=5_000)
        except (PlaywrightError, OSError):
            return ()
        return ((Path("evidence") / name).as_posix(),)

    async def _execute_case(
        self,
        run_id: str,
        page: Page,
        plan: CompiledWebPlan,
        evidence_root: Path,
        events: _SecurityEvents,
    ) -> WebCaseExecutionResult:
        case_started = monotonic()
        results: list[WebStepExecutionResult] = []
        case_status: WebResultStatus = "passed"
        for instruction in plan.instructions:
            if run_id in self._cancelled:
                case_status = "cancelled"
                break
            step_started = monotonic()
            evidence: tuple[str, ...] = ()
            try:
                evidence = await _run_instruction(
                    page,
                    instruction,
                    self.value_resolver,
                    evidence_root,
                )
                await events.settle(
                    browser_effect_possible=instruction.operation
                    in {"click", "fill", "select", "check", "uncheck", "press"}
                )
                current_origin = effective_origin(page.url)
                if events.code is not None:
                    raise _StepFailure(
                        events.code,
                        "the page attempted a browser effect outside the approved Web scope",
                        status="error",
                    )
                if current_origin is not None and current_origin not in plan.allowed_origins:
                    raise _StepFailure(
                        "ORIGIN_DENIED",
                        "the page left the exact configured Origin allowlist",
                        status="error",
                    )
            except _StepFailure as exc:
                case_status = exc.status
                evidence = await self._failure_screenshot(
                    page,
                    evidence_root,
                    plan.case_id,
                    instruction.step_id,
                )
                results.append(
                    WebStepExecutionResult(
                        step_id=instruction.step_id,
                        status=exc.status,
                        duration_ms=max(0, int((monotonic() - step_started) * 1000)),
                        error_code=exc.code,
                        message=exc.message,
                        current_url=(
                            page.url
                            if effective_origin(page.url) in plan.allowed_origins
                            else None
                        ),
                        evidence=evidence,
                    )
                )
                break
            except PlaywrightTimeoutError:
                assertion = (
                    instruction.operation.startswith("expect_")
                    or instruction.operation == "wait_for"
                )
                case_status = "failed" if assertion else "error"
                code = "EXPECTATION_FAILED" if assertion else "ACTION_TIMEOUT"
                evidence = await self._failure_screenshot(
                    page,
                    evidence_root,
                    plan.case_id,
                    instruction.step_id,
                )
                results.append(
                    WebStepExecutionResult(
                        step_id=instruction.step_id,
                        status=case_status,
                        duration_ms=max(0, int((monotonic() - step_started) * 1000)),
                        error_code=code,
                        message="the Web step did not complete within its approved timeout",
                        current_url=(
                            page.url
                            if effective_origin(page.url) in plan.allowed_origins
                            else None
                        ),
                        evidence=evidence,
                    )
                )
                break
            except AssertionError:
                case_status = "failed"
                evidence = await self._failure_screenshot(
                    page,
                    evidence_root,
                    plan.case_id,
                    instruction.step_id,
                )
                results.append(
                    WebStepExecutionResult(
                        step_id=instruction.step_id,
                        status="failed",
                        duration_ms=max(0, int((monotonic() - step_started) * 1000)),
                        error_code="EXPECTATION_FAILED",
                        message="the Web expectation did not match the observed page state",
                        current_url=(
                            page.url
                            if effective_origin(page.url) in plan.allowed_origins
                            else None
                        ),
                        evidence=evidence,
                    )
                )
                break
            except (PlaywrightError, TimeoutError):
                if run_id in self._cancelled:
                    case_status = "cancelled"
                    break
                case_status = "error"
                await events.settle()
                code = events.code or "BROWSER_ACTION_ERROR"
                evidence = await self._failure_screenshot(
                    page,
                    evidence_root,
                    plan.case_id,
                    instruction.step_id,
                )
                results.append(
                    WebStepExecutionResult(
                        step_id=instruction.step_id,
                        status="error",
                        duration_ms=max(0, int((monotonic() - step_started) * 1000)),
                        error_code=code,
                        message=(
                            "the page attempted a browser effect outside the approved Web scope"
                            if events.code is not None
                            else "the fixed Chromium adapter could not complete the Web step"
                        ),
                        current_url=(
                            page.url
                            if effective_origin(page.url) in plan.allowed_origins
                            else None
                        ),
                        evidence=evidence,
                    )
                )
                break
            else:
                results.append(
                    WebStepExecutionResult(
                        step_id=instruction.step_id,
                        status="passed",
                        duration_ms=max(0, int((monotonic() - step_started) * 1000)),
                        current_url=(
                            page.url
                            if effective_origin(page.url) in plan.allowed_origins
                            else None
                        ),
                        evidence=evidence,
                    )
                )
        if run_id in self._cancelled:
            case_status = "cancelled"
        return WebCaseExecutionResult(
            case_id=plan.case_id,
            status=case_status,
            duration_ms=max(0, int((monotonic() - case_started) * 1000)),
            steps=tuple(results),
        )

    async def execute(
        self,
        run_id: str,
        plans: tuple[CompiledWebPlan, ...],
        run_dir: Path,
    ) -> WebExecutionOutcome:
        if not plans:
            raise WebRunExecutionError(
                "VALIDATION_FAILED",
                "the fixed Chromium adapter received no compiled Web plans",
                recovery="generate a fresh non-empty Web run preview",
            )
        selected = select_environment(self.context, plans[0].environment)
        if any(plan.environment != selected.name for plan in plans):
            raise WebRunExecutionError(
                "SCOPE_MISMATCH",
                "the fixed Chromium adapter received mixed environments",
                recovery="generate a fresh single-environment Web run preview",
            )
        evidence_root = run_dir / "evidence"
        started_at = datetime.now(UTC)
        case_results: list[WebCaseExecutionResult] = []
        try:
            async with async_playwright() as playwright:
                try:
                    browser = await playwright.chromium.launch(headless=selected.browser.headless)
                except PlaywrightError as exc:
                    raise WebRunExecutionError(
                        "BROWSER_UNAVAILABLE",
                        "the fixed Chromium runtime could not be launched",
                        recovery="repair the installed QA Auto Chromium runtime and retry",
                    ) from exc
                self._browsers[run_id] = browser
                record_video = (
                    str(evidence_root)
                    if selected.browser.evidence.video == "on_failure"
                    else None
                )
                context = await browser.new_context(
                    accept_downloads=False,
                    record_video_dir=record_video,
                    service_workers="block",
                )
                context.set_default_timeout(selected.browser.default_timeout_ms)
                if selected.browser.evidence.trace == "on_failure":
                    await context.tracing.start(screenshots=True, snapshots=True, sources=False)
                page = await context.new_page()
                video = page.video
                events = _SecurityEvents()
                allowed = frozenset(selected.allowed_origins)
                await self._install_guards(context, page, allowed, events)
                for plan in plans:
                    if run_id in self._cancelled:
                        break
                    case_results.append(
                        await self._execute_case(run_id, page, plan, evidence_root, events)
                    )
                failed = any(result.status in {"failed", "error"} for result in case_results)
                if selected.browser.evidence.trace == "on_failure":
                    with suppress(PlaywrightError):
                        if failed:
                            await context.tracing.stop(path=evidence_root / "trace.zip")
                        else:
                            await context.tracing.stop()
                with suppress(PlaywrightError):
                    await context.close()
                if video is not None:
                    try:
                        video_path = Path(await video.path())
                        if failed:
                            video_path.replace(evidence_root / "run-video.webm")
                        else:
                            video_path.unlink(missing_ok=True)
                    except (OSError, PlaywrightError):
                        pass
                with suppress(PlaywrightError):
                    await browser.close()
        finally:
            self._browsers.pop(run_id, None)

        if run_id in self._cancelled:
            completed = {result.case_id for result in case_results}
            case_results.extend(
                WebCaseExecutionResult(
                    case_id=plan.case_id,
                    status="cancelled",
                    duration_ms=0,
                    steps=(),
                )
                for plan in plans
                if plan.case_id not in completed
            )
        status: WebResultStatus
        statuses = {result.status for result in case_results}
        if "error" in statuses:
            status = "error"
        elif "failed" in statuses:
            status = "failed"
        elif "cancelled" in statuses:
            status = "cancelled"
        elif statuses == {"skipped"}:
            status = "skipped"
        else:
            status = "passed"
        return WebExecutionOutcome(
            status=status,
            started_at=started_at,
            finished_at=datetime.now(UTC),
            cases=tuple(case_results),
            error_code="RUN_CANCELLED" if status == "cancelled" else None,
        )

    async def cancel(self, run_id: str) -> bool:
        browser = self._browsers.get(run_id)
        if browser is None:
            return False
        self._cancelled.add(run_id)
        try:
            await browser.close()
        except PlaywrightError:
            pass
        return True
