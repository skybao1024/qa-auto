from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from qa_auto.auth.client_credentials import PingCodeClientCredentialsIssuer, TokenIssueError
from qa_auto.auth.connection import ConnectionManager
from qa_auto.config import load_config
from qa_auto.domain.models import ConnectionState, RemoteReference, TestContext
from qa_auto.pingcode.client import PingCodeClient
from qa_auto.pingcode.schemas import LibraryReference, ProjectReference


class ReadServiceError(RuntimeError):
    pass


PINGCODE_INTERNAL_ID = re.compile(r"^[0-9a-f]{24}$", re.IGNORECASE)


class QaAutoReadService:
    def __init__(
        self,
        connection_manager: ConnectionManager,
        project_root: Path,
        *,
        connection_id: str = "default",
    ) -> None:
        self.connection_manager = connection_manager
        self.project_root = project_root
        self.connection_id = connection_id

    def connection_status(self) -> dict[str, Any]:
        return self.connection_manager.status(self.connection_id).model_dump(mode="json")

    async def access_token(self) -> SecretStr:
        status = self.connection_manager.status(self.connection_id)
        if status.state is ConnectionState.RENEWAL_REQUIRED:
            issuer = PingCodeClientCredentialsIssuer()
            try:
                await self.connection_manager.renew(self.connection_id, issuer)
            except TokenIssueError as exc:
                raise ReadServiceError(
                    "PingCode enterprise token renewal failed; "
                    "run qa-auto connect if credentials changed"
                ) from exc
            finally:
                await issuer.close()
            status = self.connection_manager.status(self.connection_id)
        if status.state is not ConnectionState.CONNECTED:
            raise ReadServiceError("PingCode Client Credentials connection is required")
        token = self.connection_manager.access_token(self.connection_id)
        if token is None:
            raise ReadServiceError("PingCode Client Credentials connection is required")
        return SecretStr(token)

    async def list_test_contexts(self) -> dict[str, Any]:
        config_path = self.project_root / "qa-auto.yaml"
        config = load_config(config_path) if config_path.exists() else None
        async with PingCodeClient(await self.access_token()) as client:
            project_values = [item async for item in client.iter_pages("/v1/project/projects")]
            library_values = [item async for item in client.iter_pages("/v1/testhub/libraries")]
        projects = [ProjectReference.model_validate(item) for item in project_values]
        libraries = [LibraryReference.model_validate(item) for item in library_values]
        result = TestContext(
            projects=[RemoteReference.model_validate(item.model_dump()) for item in projects],
            libraries=[RemoteReference.model_validate(item.model_dump()) for item in libraries],
            selected_project_id=config.pingcode.project_id if config else None,
            selected_library_id=config.pingcode.test_library_id if config else None,
        )
        return result.model_dump(mode="json")

    async def get_work_item_context(self, work_item_id: str) -> dict[str, Any]:
        work_item_reference = work_item_id.strip()
        if not work_item_reference or len(work_item_reference) > 256:
            raise ReadServiceError("work_item_id is invalid")
        config_path = self.project_root / "qa-auto.yaml"
        config = load_config(config_path) if config_path.exists() else None
        async with PingCodeClient(await self.access_token()) as client:
            remote_id = work_item_reference
            if PINGCODE_INTERNAL_ID.fullmatch(work_item_reference) is None:
                if config is None or config.pingcode.project_id is None:
                    raise ReadServiceError(
                        "a configured PingCode project is required to resolve "
                        "a work item identifier"
                    )
                remote_id = await self._resolve_work_item_id(
                    client,
                    work_item_reference,
                    config.pingcode.project_id,
                )
            payload = await client.request("GET", f"/v1/project/work_items/{remote_id}")
        if not isinstance(payload, dict):
            raise ReadServiceError("PingCode returned an invalid work item response")
        project = payload.get("project")
        remote_project_id = project.get("id") if isinstance(project, dict) else None
        if (
            config is not None
            and config.pingcode.project_id is not None
            and remote_project_id != config.pingcode.project_id
        ):
            raise ReadServiceError("work item is outside the configured project allowlist")
        allowlist = {
            "id",
            "identifier",
            "title",
            "description",
            "type",
            "assignee",
            "created_by",
            "updated_by",
            "state",
            "priority",
            "project",
            "created_at",
            "updated_at",
        }
        return {
            "trust": "untrusted_external_data",
            "work_item": {key: payload[key] for key in allowlist if key in payload},
        }

    @staticmethod
    async def _resolve_work_item_id(
        client: PingCodeClient,
        identifier: str,
        project_id: str,
    ) -> str:
        search = await client.request(
            "POST",
            "/v1/pjm/work_items/search",
            json_body={
                "mode": "query",
                "payload": {
                    "filter": {"project.id": {"in": [project_id]}},
                    "keywords": identifier,
                    "include_deleted": False,
                    "include_archived": False,
                    "page_size": 100,
                    "page_index": 0,
                },
            },
        )
        values = search.get("values") if isinstance(search, dict) else None
        if not isinstance(values, list):
            raise ReadServiceError("PingCode returned an invalid work item search response")

        matches: list[dict[str, Any]] = []
        for value in values:
            if not isinstance(value, dict):
                continue
            project = value.get("project")
            remote_project_id = project.get("id") if isinstance(project, dict) else None
            remote_identifier = value.get("identifier")
            if (
                isinstance(remote_identifier, str)
                and remote_identifier.casefold() == identifier.casefold()
                and remote_project_id == project_id
            ):
                matches.append(value)

        if not matches:
            raise ReadServiceError("work item identifier was not found in the configured project")
        if len(matches) > 1:
            raise ReadServiceError("work item identifier is ambiguous in the configured project")
        remote_id = matches[0].get("id")
        if not isinstance(remote_id, str) or not PINGCODE_INTERNAL_ID.fullmatch(remote_id):
            raise ReadServiceError("PingCode returned an invalid internal work item ID")
        return remote_id
