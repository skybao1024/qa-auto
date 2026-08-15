from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from qa_auto.config import load_config
from qa_auto.defects.remote_models import (
    PingCodeBugCreatePayload,
    PingCodeBugCreateResult,
    PingCodeBugSchema,
    PingCodeBugSubmissionCandidate,
    PingCodeBugSubmissionPreview,
    PingCodeBugSubmissionResult,
    PingCodeBugType,
    PingCodeWorkItemProperty,
    PingCodeWorkItemState,
    safe_property_options,
)
from qa_auto.defects.service import DefectDraftService
from qa_auto.pingcode.client import PINGCODE_RESOURCE_ID, PingCodeClient
from qa_auto.pingcode.errors import PingCodeError
from qa_auto.security.redaction import redact_text
from qa_auto.storage.database import Database

AccessTokenProvider = Callable[[], Awaitable[SecretStr]]
ClientFactory = Callable[[SecretStr], PingCodeClient]


def _digest(payload: object) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


class PingCodeBugService:
    """Discover the live PUL Bug contract and submit confirmed failed tests.

    PingCode, not this service, authorizes API operations. Local checks only preserve the
    configured project boundary, exact-preview confirmation, redaction, and idempotency.
    """

    def __init__(
        self,
        database: Database,
        project_root: Path,
        access_token_provider: AccessTokenProvider,
        *,
        client_factory: ClientFactory | None = None,
    ) -> None:
        self.database = database
        self.project_root = project_root.resolve()
        self.access_token_provider = access_token_provider
        self.client_factory = client_factory or PingCodeClient
        self.local_drafts = DefectDraftService(database, project_root)

    def _configured_project_id(self) -> str:
        config = load_config(self.project_root / "qa-auto.yaml")
        project_id = config.pingcode.project_id
        if project_id is None:
            raise ValueError("a configured PingCode project allowlist is required")
        return project_id

    async def discover_schema(self) -> PingCodeBugSchema:
        project_id = self._configured_project_id()
        async with self.client_factory(await self.access_token_provider()) as client:
            types = [
                item
                async for item in client.iter_pages(
                    "/v1/project/work_item/types",
                    params={"project_id": project_id},
                )
            ]
            bug_types = [item for item in types if item.get("group") == "bug"]
            if len(bug_types) != 1:
                raise ValueError("configured project must expose exactly one Bug work-item type")
            bug_type = self._bug_type(bug_types[0])
            state_values = [
                item
                async for item in client.iter_pages(
                    "/v1/project/work_item/states",
                    params={
                        "project_id": project_id,
                        "work_item_type_id": bug_type.id,
                    },
                )
            ]
            property_values = [
                item
                async for item in client.iter_pages(
                    "/v1/project/work_item/properties",
                    params={
                        "project_id": project_id,
                        "work_item_type_id": bug_type.id,
                    },
                )
            ]
        states = tuple(self._state(item) for item in state_values)
        properties = tuple(self._property(item) for item in property_values)
        pending = [state.id for state in states if state.type.casefold() == "pending"]
        return PingCodeBugSchema(
            project_id=project_id,
            bug_type=bug_type,
            states=states,
            properties=properties,
            default_state_id=pending[0] if len(pending) == 1 else None,
        )

    async def preview(
        self,
        run_id: str,
        *,
        state_id: str | None = None,
        dedup_window: str | None = None,
    ) -> PingCodeBugSubmissionPreview:
        schema = await self.discover_schema()
        selected_state_id = state_id or schema.default_state_id
        valid_state_ids = {item.id for item in schema.states}
        if selected_state_id is None:
            raise ValueError(
                "PingCode did not expose exactly one pending Bug state; "
                "select one discovered state_id"
            )
        if selected_state_id not in valid_state_ids:
            raise ValueError("state_id is not part of the discovered Bug state scheme")
        local_preview = self.local_drafts.preview(run_id, dedup_window=dedup_window)
        candidates: list[PingCodeBugSubmissionCandidate] = []
        for item in local_preview.candidates:
            draft = item.draft
            existing = self.database.get_defect_draft_record(
                project_id=draft.local_project_id,
                failure_fingerprint=draft.failure.fingerprint,
                dedup_window=draft.dedup_window,
            )
            request = PingCodeBugCreatePayload(
                project_id=schema.project_id,
                type_id=schema.bug_type.id,
                title=draft.title,
                description=self._description(draft.model_dump(mode="json")),
                state_id=selected_state_id,
            )
            candidates.append(
                PingCodeBugSubmissionCandidate(
                    draft=draft,
                    request=request,
                    existing_status=str(existing["status"]) if existing else None,
                    existing_remote_work_item_id=(
                        str(existing["remote_work_item_id"])
                        if existing and existing["remote_work_item_id"]
                        else None
                    ),
                )
            )
        preview_payload = [item.model_dump(mode="json") for item in candidates]
        preview_id = f"bug-submit-preview-{_digest(preview_payload)[:32]}"
        return PingCodeBugSubmissionPreview(
            preview_id=preview_id,
            run_id=run_id,
            bug_schema=schema,
            candidates=tuple(candidates),
        )

    async def create(
        self,
        run_id: str,
        *,
        confirmed_preview_id: str,
        confirmed: bool,
        state_id: str | None = None,
        dedup_window: str | None = None,
    ) -> PingCodeBugSubmissionResult:
        preview = await self.preview(
            run_id,
            state_id=state_id,
            dedup_window=dedup_window,
        )
        if not confirmed or confirmed_preview_id != preview.preview_id:
            raise ValueError("exact PingCode Bug submission preview was not explicitly confirmed")
        results: list[PingCodeBugCreateResult] = []
        writes = 0
        async with self.client_factory(await self.access_token_provider()) as client:
            for candidate in preview.candidates:
                if (
                    candidate.existing_status == "published"
                    and candidate.existing_remote_work_item_id is not None
                ):
                    results.append(
                        PingCodeBugCreateResult(
                            draft_id=candidate.draft.draft_id,
                            state="duplicate",
                            remote_work_item_id=candidate.existing_remote_work_item_id,
                            reason="failure fingerprint already maps to a published PingCode Bug",
                        )
                    )
                    continue
                payload = candidate.request.model_dump(mode="json")
                reserved = self.database.reserve_idempotency(
                    candidate.draft.idempotency_key,
                    "create_pingcode_bug",
                    payload,
                )
                if not reserved:
                    record = self.database.get_idempotency(candidate.draft.idempotency_key)
                    results.append(
                        PingCodeBugCreateResult(
                            draft_id=candidate.draft.draft_id,
                            state="recovery_required",
                            remote_work_item_id=(
                                str(record["response_ref"])
                                if record and record.get("response_ref")
                                else None
                            ),
                            reason="an identical create is already pending or completed locally",
                        )
                    )
                    continue
                try:
                    response = await client.request(
                        "POST",
                        "/v1/project/work_items",
                        json_body=payload,
                    )
                    remote_id, identifier = self._created_reference(
                        response, preview.bug_schema
                    )
                except PingCodeError as exc:
                    status = "failed" if 400 <= exc.status_code < 500 else "uncertain"
                    self.database.fail_idempotency(candidate.draft.idempotency_key, status=status)
                    self.database.audit(
                        trace_id=preview.preview_id,
                        actor="enterprise_application",
                        action="create_pingcode_bug",
                        resource=candidate.draft.draft_id,
                        outcome=status,
                    )
                    raise
                except ValueError:
                    self.database.fail_idempotency(
                        candidate.draft.idempotency_key,
                        status="uncertain",
                    )
                    self.database.audit(
                        trace_id=preview.preview_id,
                        actor="enterprise_application",
                        action="create_pingcode_bug",
                        resource=candidate.draft.draft_id,
                        outcome="uncertain",
                    )
                    raise
                self.database.complete_idempotency(candidate.draft.idempotency_key, remote_id)
                self.database.save_defect_draft(
                    candidate.draft,
                    status="published",
                    remote_work_item_id=remote_id,
                )
                self.database.audit(
                    trace_id=preview.preview_id,
                    actor="enterprise_application",
                    action="create_pingcode_bug",
                    resource=candidate.draft.draft_id,
                    outcome="created",
                )
                writes += 1
                results.append(
                    PingCodeBugCreateResult(
                        draft_id=candidate.draft.draft_id,
                        state="created",
                        remote_work_item_id=remote_id,
                        remote_identifier=identifier,
                    )
                )
        return PingCodeBugSubmissionResult(
            preview_id=preview.preview_id,
            run_id=run_id,
            results=tuple(results),
            pingcode_writes=writes,
        )

    @staticmethod
    def _bug_type(value: dict[str, Any]) -> PingCodeBugType:
        identifier = value.get("id")
        name = value.get("name")
        if not isinstance(identifier, str) or not isinstance(name, str):
            raise ValueError("PingCode returned an invalid Bug work-item type")
        return PingCodeBugType(id=identifier, name=name)

    @staticmethod
    def _state(value: dict[str, Any]) -> PingCodeWorkItemState:
        identifier = value.get("id")
        name = value.get("name")
        state_type = value.get("type")
        if (
            not isinstance(identifier, str)
            or not identifier
            or not isinstance(name, str)
            or not name
            or not isinstance(state_type, str)
            or not state_type
        ):
            raise ValueError("PingCode returned an invalid Bug state")
        return PingCodeWorkItemState(id=identifier, name=name, type=state_type)

    @staticmethod
    def _property(value: dict[str, Any]) -> PingCodeWorkItemProperty:
        identifier = value.get("id")
        name = value.get("name")
        property_type = value.get("type")
        if (
            not isinstance(identifier, str)
            or not identifier
            or not isinstance(name, str)
            or not name
            or not isinstance(property_type, str)
            or not property_type
        ):
            raise ValueError("PingCode returned an invalid Bug property")
        return PingCodeWorkItemProperty(
            id=identifier,
            name=name,
            type=property_type,
            options=safe_property_options(value.get("options")),
        )

    @staticmethod
    def _description(draft: dict[str, Any]) -> str:
        failure = draft["failure"]
        evidence = draft["evidence"]
        text = (
            "QA Auto detected an automated test failure.\n\n"
            f"Run: {draft['source_run_id']}\n"
            f"Revision: {draft['revision']}\n"
            f"Environment: {draft['environment']}\n"
            f"Case: {failure['case_name']} ({failure['local_case_id']})\n"
            f"Result: {failure['status']}\n"
            f"Fingerprint: {failure['fingerprint']}\n\n"
            f"Failure summary:\n{failure['normalized_failure_summary']}\n\n"
            f"Local evidence: {evidence['report_relative_path']}"
        )
        return redact_text(text)[:20_000]

    @staticmethod
    def _created_reference(
        response: Any,
        schema: PingCodeBugSchema,
    ) -> tuple[str, str | None]:
        if not isinstance(response, dict):
            raise ValueError("PingCode returned an invalid create response")
        remote_id = response.get("id")
        if not isinstance(remote_id, str) or PINGCODE_RESOURCE_ID.fullmatch(remote_id) is None:
            raise ValueError("PingCode returned an invalid created work-item ID")
        project = response.get("project")
        if isinstance(project, dict) and project.get("id") != schema.project_id:
            raise ValueError("created work item is outside the configured project allowlist")
        identifier = response.get("identifier")
        return remote_id, identifier if isinstance(identifier, str) else None
