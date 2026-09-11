from __future__ import annotations

import hashlib
import json
import os
import secrets
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Literal, cast

from qa_auto.runtime import RuntimeContext
from qa_auto.services.case_lifecycle import (
    CaseLifecycleError,
    load_case_index,
    plan_case_execution,
)
from qa_auto.web.execution import (
    MAX_RESULT_BYTES,
    WebCaseExecutionResult,
    WebExecutionOutcome,
    WebResultStatus,
    WebRunExecutionService,
    _safe_run_reference,
    _totals,
    _write_evidence,
    _write_json,
)
from qa_auto.web.planning import (
    WebExecutionSurface,
    WebRunPlanningError,
    WebRunPlanningService,
)

MAX_BATCH_PREVIEWS = 128
BATCH_PREVIEW_LIFETIME = timedelta(minutes=15)


class WebRunBatchError(ValueError):
    def __init__(self, code: str, message: str, *, recovery: str) -> None:
        super().__init__(f"{code}: {message} Recovery: {recovery}")
        self.code = code
        self.message = message
        self.recovery = recovery


@dataclass(frozen=True)
class _BatchShard:
    shard_id: str
    wave: int
    execution_mode: Literal["parallel", "serial"]
    parallel_safe: bool
    risk: Literal["readonly", "mutating"]
    case_ids: tuple[str, ...]
    preview_id: str
    scope_digest: str


@dataclass(frozen=True)
class _BatchPreview:
    context: RuntimeContext
    batch_id: str
    preview_id: str
    scope_digest: str
    environment: str
    execution_surface: WebExecutionSurface
    expires_at: datetime
    case_ids: tuple[str, ...]
    shards: tuple[_BatchShard, ...]
    response: dict[str, object]


_BATCH_PREVIEWS: OrderedDict[tuple[str, str], _BatchPreview] = OrderedDict()


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _digest(value: object) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _remember(key: tuple[str, str], preview: _BatchPreview) -> None:
    _BATCH_PREVIEWS[key] = preview
    _BATCH_PREVIEWS.move_to_end(key)
    while len(_BATCH_PREVIEWS) > MAX_BATCH_PREVIEWS:
        _BATCH_PREVIEWS.popitem(last=False)


def _parse_time(value: object) -> datetime:
    if not isinstance(value, str):
        raise WebRunBatchError(
            "VALIDATION_FAILED",
            "a child run preview has no bounded expiration",
            recovery="generate a fresh sharded run preview",
        )
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise WebRunBatchError(
            "VALIDATION_FAILED",
            "a child run preview has an invalid expiration",
            recovery="generate a fresh sharded run preview",
        ) from exc
    if parsed.tzinfo is None:
        raise WebRunBatchError(
            "VALIDATION_FAILED",
            "a child run preview expiration lacks a timezone",
            recovery="generate a fresh sharded run preview",
        )
    return parsed.astimezone(UTC)


def _batch_run_id() -> str:
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    return f"web-run-batch-{timestamp}-{secrets.token_hex(6)}"


def _outcome_status(cases: tuple[WebCaseExecutionResult, ...]) -> WebResultStatus:
    statuses = {case.status for case in cases}
    if "error" in statuses:
        return "error"
    if "failed" in statuses:
        return "failed"
    if "cancelled" in statuses:
        return "cancelled"
    if statuses == {"skipped"}:
        return "skipped"
    return "passed"


class WebRunBatchService:
    def __init__(
        self,
        context: RuntimeContext,
        *,
        clock: Callable[[], datetime] | None = None,
        execution_service_factory: Callable[[], WebRunExecutionService] | None = None,
        batch_run_id_factory: Callable[[], str] | None = None,
    ) -> None:
        self.context = context
        self.clock = clock or (lambda: datetime.now(UTC))
        self.planning = WebRunPlanningService(context, clock=self.clock)
        self.execution_service_factory = execution_service_factory or (
            lambda: WebRunExecutionService(context, clock=self.clock)
        )
        self.batch_run_id_factory = batch_run_id_factory or _batch_run_id

    @property
    def _workspace_key(self) -> str:
        return str(self.context.workspace_root)

    def preview(
        self,
        environment: str,
        *,
        tags: list[str] | None = None,
        priorities: list[str] | None = None,
        case_ids: list[str] | None = None,
        max_parallel_shards: int = 4,
        target_cases_per_shard: int = 5,
        execution_surface: WebExecutionSurface = "codex_in_app_browser",
    ) -> dict[str, object]:
        if execution_surface != "codex_in_app_browser":
            raise WebRunBatchError(
                "VALIDATION_FAILED",
                "sharded execution requires the Codex App in-app Browser",
                recovery="use the fixed codex_in_app_browser execution surface",
            )
        discovery = self.planning.discover(
            environment,
            tags=tags,
            priorities=priorities,
            case_ids=case_ids,
        )
        selected = discovery["selected"]
        excluded = discovery["excluded"]
        if not isinstance(selected, list) or not isinstance(excluded, list):
            raise WebRunBatchError(
                "VALIDATION_FAILED",
                "runnable case discovery returned an invalid result",
                recovery="repair the workspace and generate a fresh batch preview",
            )
        try:
            index = load_case_index(self.context)
        except CaseLifecycleError as exc:
            raise WebRunBatchError(
                "CASE_INDEX_UNAVAILABLE",
                "the approved case index is unavailable for sharded planning",
                recovery="repair the local Case v2 assets and retry",
            ) from exc
        safe_case_ids: list[str] = []
        batch_excluded = [dict(item) for item in excluded if isinstance(item, dict)]
        for case_id in selected:
            if not isinstance(case_id, str) or case_id not in index:
                raise WebRunBatchError(
                    "VALIDATION_FAILED",
                    "runnable case discovery no longer matches the Case v2 index",
                    recovery="generate a fresh batch preview from a stable workspace",
                )
            case = index[case_id][0]
            if case.risk == "destructive":
                batch_excluded.append(
                    {
                        "case_id": case_id,
                        "reasons": ["destructive_requires_separate_scope"],
                    }
                )
                continue
            safe_case_ids.append(case_id)
        if not safe_case_ids:
            raise WebRunBatchError(
                "NO_RUNNABLE_CASES",
                "no approved non-destructive cases have runnable automation for this batch",
                recovery="generate supported automation or select another approved scope",
            )

        try:
            execution_plan = plan_case_execution(
                tuple(index[case_id][0] for case_id in safe_case_ids),
                max_parallel_shards=max_parallel_shards,
                target_cases_per_shard=target_cases_per_shard,
            )
        except CaseLifecycleError as exc:
            raise WebRunBatchError(
                exc.code,
                exc.message,
                recovery=exc.recovery,
            ) from exc
        raw_shards = execution_plan.get("shards")
        if not isinstance(raw_shards, list) or not raw_shards:
            raise WebRunBatchError(
                "VALIDATION_FAILED",
                "the exact case scope produced no execution shards",
                recovery="generate a fresh non-empty batch preview",
            )
        now = self.clock().astimezone(UTC)
        batch_seed = {
            "workspace_root": self._workspace_key,
            "environment": environment,
            "execution_surface": execution_surface,
            "case_ids": safe_case_ids,
            "max_parallel_shards": max_parallel_shards,
            "target_cases_per_shard": target_cases_per_shard,
            "created_at": now.isoformat(),
        }
        batch_id = f"web-batch-{_digest(batch_seed)[:32]}"
        shards: list[_BatchShard] = []
        shard_responses: list[dict[str, object]] = []
        expirations: list[datetime] = []
        for raw_shard in raw_shards:
            if not isinstance(raw_shard, dict):
                raise WebRunBatchError(
                    "VALIDATION_FAILED",
                    "the execution shard plan is invalid",
                    recovery="generate a fresh batch preview",
                )
            shard_id = raw_shard.get("shard_id")
            shard_case_ids = raw_shard.get("case_ids")
            wave = raw_shard.get("wave")
            execution_mode = raw_shard.get("execution_mode")
            parallel_safe = raw_shard.get("parallel_safe")
            risk = raw_shard.get("risk")
            if (
                not isinstance(shard_id, str)
                or not isinstance(shard_case_ids, list)
                or not shard_case_ids
                or any(not isinstance(item, str) for item in shard_case_ids)
                or not isinstance(wave, int)
                or isinstance(wave, bool)
                or wave < 1
                or execution_mode not in {"parallel", "serial"}
                or type(parallel_safe) is not bool
                or risk not in {"readonly", "mutating"}
            ):
                raise WebRunBatchError(
                    "VALIDATION_FAILED",
                    "the execution shard plan contains an invalid shard",
                    recovery="generate a fresh batch preview",
                )
            child = self.planning.preview(
                environment,
                tags=None,
                priorities=None,
                case_ids=cast(list[str], shard_case_ids),
                execution_surface=execution_surface,
                batch_id=batch_id,
                shard_id=shard_id,
                batch_max_parallel=max_parallel_shards,
                parallel_safe=parallel_safe,
            )
            child_preview_id = child.get("preview_id")
            child_scope_digest = child.get("scope_digest")
            if not isinstance(child_preview_id, str) or not isinstance(
                child_scope_digest, str
            ):
                raise WebRunBatchError(
                    "VALIDATION_FAILED",
                    "a child run preview has no exact scope identity",
                    recovery="generate a fresh batch preview",
                )
            expirations.append(_parse_time(child.get("expires_at")))
            shard = _BatchShard(
                shard_id=shard_id,
                wave=wave,
                execution_mode=cast(Literal["parallel", "serial"], execution_mode),
                parallel_safe=parallel_safe,
                risk=cast(Literal["readonly", "mutating"], risk),
                case_ids=tuple(cast(list[str], shard_case_ids)),
                preview_id=child_preview_id,
                scope_digest=child_scope_digest,
            )
            shards.append(shard)
            shard_responses.append(
                {
                    **raw_shard,
                    "preview_id": child_preview_id,
                    "scope_digest": child_scope_digest,
                }
            )

        expires_at = min(
            [now + BATCH_PREVIEW_LIFETIME, *expirations]
        )
        scope = {
            "operation": "web_run_batch_v2",
            "workspace_root": self._workspace_key,
            "batch_id": batch_id,
            "environment": environment,
            "execution_surface": execution_surface,
            "case_ids": safe_case_ids,
            "execution_plan": execution_plan,
            "excluded": batch_excluded,
            "created_at": now.isoformat(),
            "expires_at": expires_at.isoformat(),
            "shards": shard_responses,
        }
        digest = _digest(scope)
        preview_id = f"web-batch-preview-{digest}"
        response: dict[str, object] = {
            "preview_id": preview_id,
            "scope_digest": f"sha256:{digest}",
            "batch_id": batch_id,
            "environment": environment,
            "execution_surface": execution_surface,
            "case_ids": safe_case_ids,
            "execution_plan": {
                **execution_plan,
                "shards": shard_responses,
            },
            "excluded": batch_excluded,
            "expires_at": expires_at.isoformat(),
            "authorization_required": False,
            "browser_execution": "awaiting_codex_app_browser_observations",
        }
        preview = _BatchPreview(
            context=self.context,
            batch_id=batch_id,
            preview_id=preview_id,
            scope_digest=f"sha256:{digest}",
            environment=environment,
            execution_surface=execution_surface,
            expires_at=expires_at,
            case_ids=tuple(safe_case_ids),
            shards=tuple(shards),
            response=response,
        )
        _remember((self._workspace_key, preview_id), preview)
        return response

    async def execute(
        self,
        *,
        preview_id: str,
        scope_digest: str,
        confirmed: bool,
        observed_shards: list[dict[str, object]] | None,
    ) -> dict[str, object]:
        if not confirmed:
            raise WebRunBatchError(
                "AUTHORIZATION_REQUIRED",
                "the exact sharded Web run scope was not authorized",
                recovery="authorize the unchanged selected cases and environment",
            )
        key = (self._workspace_key, preview_id)
        preview = _BATCH_PREVIEWS.get(key)
        if (
            preview is None
            or preview.scope_digest != scope_digest
            or self.clock().astimezone(UTC) > preview.expires_at
        ):
            raise WebRunBatchError(
                "SCOPE_MISMATCH",
                "the sharded Web run preview is missing, changed, or expired",
                recovery="generate a fresh batch preview",
            )
        try:
            for shard in preview.shards:
                self.planning.verify_record(shard.preview_id, shard.scope_digest)
        except WebRunPlanningError as exc:
            raise WebRunBatchError(
                "SCOPE_MISMATCH",
                "one or more child run scopes changed after batch preview",
                recovery="discard the batch and generate a fresh preview",
            ) from exc

        if observed_shards is None:
            raise WebRunBatchError(
                "VALIDATION_FAILED",
                "the Codex App Browser batch has no terminal shard observations",
                recovery="finish or stop every planned Browser shard before recording the batch",
            )
        observations: dict[str, dict[str, object]] = {}
        for item in observed_shards:
            if not isinstance(item, dict) or set(item) != {"shard_id", "observed_outcome"}:
                raise WebRunBatchError(
                    "VALIDATION_FAILED",
                    "a Browser shard observation has an invalid envelope",
                    recovery="record one exact observation for every planned shard",
                )
            shard_id = item.get("shard_id")
            observed_outcome = item.get("observed_outcome")
            if (
                not isinstance(shard_id, str)
                or shard_id in observations
                or not isinstance(observed_outcome, dict)
            ):
                raise WebRunBatchError(
                    "VALIDATION_FAILED",
                    "Browser shard observations must have unique planned shard IDs",
                    recovery="record one exact observation for every planned shard",
                )
            observations[shard_id] = observed_outcome
        expected_shards = {shard.shard_id for shard in preview.shards}
        if set(observations) != expected_shards:
            raise WebRunBatchError(
                "REPORT_INCOMPLETE",
                "the Browser observations omitted or added execution shards",
                recovery="record the exact terminal result for every planned shard",
            )
        results: dict[str, dict[str, object]] = {}
        for shard in sorted(preview.shards, key=lambda item: (item.wave, item.shard_id)):
            service = self.execution_service_factory()
            try:
                results[shard.shard_id] = await service.execute(
                    preview_id=shard.preview_id,
                    scope_digest=shard.scope_digest,
                    confirmed=True,
                    authorization_expires_at=preview.expires_at.isoformat(),
                    execution_surface=preview.execution_surface,
                    observed_outcome=observations[shard.shard_id],
                )
            except Exception as exc:
                raise WebRunBatchError(
                    "BATCH_EXECUTION_FAILED",
                    "one or more exact Browser shard observations could not be committed",
                    recovery="correct the unchanged terminal observations and retry the batch",
                ) from exc

        ordered_child_runs: list[str] = []
        for shard in sorted(preview.shards, key=lambda item: (item.wave, item.shard_id)):
            result = results[shard.shard_id]
            run_id = result.get("run_id")
            if not isinstance(run_id, str):
                raise WebRunBatchError(
                    "BATCH_EXECUTION_FAILED",
                    "a completed execution shard has no stable run identity",
                    recovery="inspect the child run and rerun the batch",
                )
            ordered_child_runs.append(run_id)
        aggregate = self._aggregate(preview, tuple(ordered_child_runs))
        _BATCH_PREVIEWS.pop(key, None)
        return {
            **aggregate,
            "batch_id": preview.batch_id,
            "child_runs": [
                {
                    "shard_id": shard.shard_id,
                    "wave": shard.wave,
                    "run_id": results[shard.shard_id]["run_id"],
                    "status": results[shard.shard_id]["status"],
                }
                for shard in sorted(
                    preview.shards, key=lambda item: (item.wave, item.shard_id)
                )
            ],
        }

    def _aggregate(
        self,
        preview: _BatchPreview,
        child_run_ids: tuple[str, ...],
    ) -> dict[str, object]:
        loader = self.execution_service_factory()
        loaded = tuple(loader.load_terminal_result(run_id) for run_id in child_run_ids)
        cases_by_id: dict[str, tuple[WebCaseExecutionResult, Path, str]] = {}
        for child in loaded:
            child_run_id = cast(str, child.raw["run_id"])
            for case in child.outcome.cases:
                if case.case_id in cases_by_id:
                    raise WebRunBatchError(
                        "REPORT_INCOMPLETE",
                        "a case appears in more than one completed shard",
                        recovery="discard the invalid batch result and generate a fresh run",
                    )
                cases_by_id[case.case_id] = (case, child.run_dir, child_run_id)
        if set(cases_by_id) != set(preview.case_ids):
            raise WebRunBatchError(
                "REPORT_INCOMPLETE",
                "the completed shards omitted or added cases",
                recovery="discard the invalid batch result and generate a fresh run",
            )

        run_id = self.batch_run_id_factory()
        runs_root = self.context.workspace_root / "qa-tests/runs"
        if runs_root.is_symlink() or not runs_root.is_dir():
            raise WebRunBatchError(
                "REPORT_INCOMPLETE",
                "the local runs directory is missing or unsafe",
                recovery="repair the initialized workspace and rerun the batch",
            )
        run_dir = runs_root / run_id
        if os.path.lexists(run_dir):
            raise WebRunBatchError(
                "RUN_IN_PROGRESS",
                "the generated batch run identity already exists",
                recovery="generate a fresh batch operation",
            )
        run_dir.mkdir(mode=0o700)
        evidence_root = run_dir / "evidence"
        evidence_root.mkdir(mode=0o700)

        aggregated_cases: list[WebCaseExecutionResult] = []
        for case_id in preview.case_ids:
            case, child_dir, child_run_id = cases_by_id[case_id]
            updated_steps = []
            for step in case.steps:
                references: list[str] = []
                for reference in step.evidence:
                    relative = PurePosixPath(reference)
                    source = child_dir.joinpath(*relative.parts)
                    try:
                        resolved = source.resolve(strict=True)
                        if (
                            source.is_symlink()
                            or not resolved.is_file()
                            or not resolved.is_relative_to(child_dir)
                            or resolved.stat().st_size > MAX_RESULT_BYTES
                        ):
                            raise OSError("unsafe child evidence")
                        content = resolved.read_bytes()
                    except OSError as exc:
                        raise WebRunBatchError(
                            "REPORT_INCOMPLETE",
                            "a child failure evidence file is missing or unsafe",
                            recovery="repair or rerun the affected child shard",
                        ) from exc
                    checksum = hashlib.sha256(content).hexdigest()
                    basename = relative.name[:72]
                    filename = (
                        f"{child_run_id[-20:]}-{checksum[:12]}-{basename}"
                    )
                    _write_evidence(evidence_root / filename, content)
                    references.append(f"evidence/{filename}")
                updated_steps.append(
                    step.model_copy(update={"evidence": tuple(references)})
                )
            aggregated_cases.append(
                case.model_copy(update={"steps": tuple(updated_steps)})
            )

        cases = tuple(aggregated_cases)
        outcome = WebExecutionOutcome(
            status=_outcome_status(cases),
            started_at=min(item.outcome.started_at for item in loaded),
            finished_at=max(item.outcome.finished_at for item in loaded),
            cases=cases,
            error_code=(
                "BATCH_CHILD_ERROR"
                if any(item.outcome.status == "error" for item in loaded)
                else None
            ),
        )
        operation_id = f"execute-{run_id}"
        automation_lanes = sorted(
            {
                lane
                for item in loaded
                for lane in cast(list[str], item.raw.get("automation_lanes", ["web"]))
                if lane in {"web", "api"}
            }
        )
        _write_json(
            run_dir / "run-plan.json",
            {
                "schema": "qa-auto.run-plan/v2",
                "run_id": run_id,
                "operation_id": operation_id,
                "preview_id": preview.preview_id,
                "scope_digest": preview.scope_digest,
                "environment": preview.environment,
                "risk": "mixed",
                "execution_surface": preview.execution_surface,
                "batch_id": preview.batch_id,
                "child_run_ids": list(child_run_ids),
                "cases": [{"case_id": case_id} for case_id in preview.case_ids],
                "created_at": self.clock().astimezone(UTC).isoformat(),
            },
        )
        _write_json(
            run_dir / "raw-results.json",
            {
                "schema": "qa-auto.raw-results/v2",
                "run_id": run_id,
                "operation_id": operation_id,
                "scope_digest": preview.scope_digest,
                "browser_engine": "codex_in_app_browser",
                "api_engine": (
                    "codex_in_app_browser_playwright"
                    if "api" in automation_lanes
                    else "not_used"
                ),
                "automation_lanes": automation_lanes,
                "execution_surface": preview.execution_surface,
                "status": outcome.status,
                "started_at": outcome.started_at.astimezone(UTC).isoformat(),
                "finished_at": outcome.finished_at.astimezone(UTC).isoformat(),
                "totals": _totals(outcome),
                "cases": [case.model_dump(mode="json") for case in outcome.cases],
                "error_code": outcome.error_code,
                "cancel_requested": False,
                "batch_id": preview.batch_id,
                "child_run_ids": list(child_run_ids),
                "pingcode_writes": 0,
            },
        )
        _write_json(
            run_dir / "run-state.json",
            {"run_id": run_id, "operation_id": operation_id, "status": outcome.status},
        )
        return {
            "operation_id": operation_id,
            "run_id": run_id,
            "scope_digest": preview.scope_digest,
            "status": outcome.status,
            "totals": _totals(outcome),
            "run_dir": _safe_run_reference(run_id, "").rstrip("/"),
        }
