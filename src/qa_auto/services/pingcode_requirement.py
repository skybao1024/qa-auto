from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx
from pydantic import SecretStr

from qa_auto.auth.client_credentials import PingCodeClientCredentialsIssuer, TokenIssueError
from qa_auto.auth.keychain import CredentialStore, TokenStoreError
from qa_auto.auth.tokens import AccessToken, ClientCredentials
from qa_auto.config_v2 import ConfigV2Error, pingcode_local_config
from qa_auto.domain.models import QaErrorCode
from qa_auto.pingcode.client import PingCodeClient
from qa_auto.pingcode.errors import PingCodeError
from qa_auto.runtime import RuntimeContext
from qa_auto.security.redaction import redact, redact_text
from qa_auto.services.requirement_sources import (
    MAX_SOURCE_BYTES,
    RequirementSource,
    RequirementSourceError,
)

Sleep = Callable[[float], Awaitable[None]]
INTERNAL_WORK_ITEM_ID = re.compile(r"^[0-9a-f]{24}$", re.IGNORECASE)
STABLE_WORK_ITEM_REFERENCE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,254}$")
MAX_SEARCH_PAGES = 10


class PingCodeRequirementGateway(Protocol):
    async def issue_access_token(self, credentials: ClientCredentials) -> AccessToken: ...

    async def search_work_items(
        self,
        access_token: SecretStr,
        project_id: str,
        keywords: str,
    ) -> tuple[dict[str, Any], ...]: ...

    async def get_work_item(
        self,
        access_token: SecretStr,
        work_item_id: str,
    ) -> dict[str, Any]: ...

    async def close(self) -> None: ...


class HttpPingCodeRequirementGateway:
    """Read one explicit work item using the Phase 0 verified search/detail contract."""

    def __init__(
        self,
        base_url: str,
        *,
        client: httpx.AsyncClient | None = None,
        max_attempts: int = 3,
        sleep: Sleep | None = None,
    ) -> None:
        parts = urlsplit(base_url)
        if (
            parts.scheme != "https"
            or parts.hostname is None
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
        ):
            raise ValueError("PingCode base URL is not safe for credentials")
        self.base_url = base_url.rstrip("/")
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=self.base_url,
            timeout=30.0,
            follow_redirects=False,
        )
        self._issuer = PingCodeClientCredentialsIssuer(client=self._client)
        self._max_attempts = max_attempts
        self._sleep = sleep

    async def issue_access_token(self, credentials: ClientCredentials) -> AccessToken:
        return await self._issuer.issue(credentials)

    def _pingcode_client(self, access_token: SecretStr) -> PingCodeClient:
        options: dict[str, object] = {
            "client": self._client,
            "max_attempts": self._max_attempts,
        }
        if self._sleep is not None:
            options["sleep"] = self._sleep
        return PingCodeClient(access_token, **options)  # type: ignore[arg-type]

    async def search_work_items(
        self,
        access_token: SecretStr,
        project_id: str,
        keywords: str,
    ) -> tuple[dict[str, Any], ...]:
        client = self._pingcode_client(access_token)
        results: list[dict[str, Any]] = []
        for page_index in range(MAX_SEARCH_PAGES):
            payload = await client.request(
                "POST",
                "/v1/pjm/work_items/search",
                json_body={
                    "mode": "query",
                    "payload": {
                        "filter": {"project.id": {"in": [project_id]}},
                        "keywords": keywords,
                        "include_deleted": False,
                        "include_archived": False,
                        "page_size": 100,
                        "page_index": page_index,
                    },
                },
            )
            if not isinstance(payload, Mapping) or not isinstance(payload.get("values"), list):
                raise ValueError("PingCode returned an invalid work item search response")
            values = payload["values"]
            results.extend(item for item in values if isinstance(item, dict))
            total = payload.get("total")
            if not isinstance(total, int) or total < 0:
                raise ValueError("PingCode returned an invalid work item search total")
            if len(results) >= total or not values:
                return tuple(results)
        raise ValueError("PingCode work item search exceeded the bounded page limit")

    async def get_work_item(
        self,
        access_token: SecretStr,
        work_item_id: str,
    ) -> dict[str, Any]:
        client = self._pingcode_client(access_token)
        payload = await client.request("GET", f"/v1/project/work_items/{work_item_id}")
        if not isinstance(payload, dict):
            raise ValueError("PingCode returned an invalid work item response")
        return payload

    async def close(self) -> None:
        await self._issuer.close()
        if self._owns_client:
            await self._client.aclose()


GatewayFactory = Callable[[str], PingCodeRequirementGateway]


def _source_error(code: str, message: str, recovery: str) -> RequirementSourceError:
    return RequirementSourceError(code, message, recovery=recovery)


def _safe_id(value: object, *, kind: str) -> str:
    if (
        not isinstance(value, str)
        or STABLE_WORK_ITEM_REFERENCE.fullmatch(value) is None
    ):
        raise ValueError(f"PingCode returned an invalid {kind} ID")
    return value


def _project_id(value: object) -> str:
    if not isinstance(value, Mapping):
        raise ValueError("PingCode work item has no project reference")
    return _safe_id(value.get("id"), kind="project")


def _reference(value: object, *, kind: str) -> tuple[str | None, str | None]:
    if value is None:
        return None, None
    if isinstance(value, str):
        return None, redact_text(" ".join(value.split()))[:255] or None
    if not isinstance(value, Mapping):
        raise ValueError(f"PingCode returned an invalid {kind} reference")
    identifier = value.get("id")
    name = value.get("name")
    safe_identifier = _safe_id(identifier, kind=kind) if identifier is not None else None
    safe_name = None
    if name is not None:
        if not isinstance(name, str):
            raise ValueError(f"PingCode returned an invalid {kind} label")
        safe_name = redact_text(" ".join(name.split())).strip()[:255] or None
    return safe_identifier, safe_name


def _bounded_remote_text(value: object, *, limit: int) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        rendered = redact_text(value)
    elif isinstance(value, Mapping | list | tuple):
        rendered = json.dumps(
            redact(value),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    else:
        rendered = redact_text(str(value))
    rendered = rendered.replace("\x00", "").strip()
    return rendered[:limit]


def _metadata_line(label: str, value: tuple[str | None, str | None]) -> str | None:
    identifier, name = value
    if identifier is None and name is None:
        return None
    if identifier is not None and name is not None:
        return f"- {label}: {name} (`{identifier}`)"
    return f"- {label}: {name or identifier}"


def _render_content(payload: Mapping[str, Any], section: str | None) -> tuple[str, str]:
    title_value = payload.get("title")
    if not isinstance(title_value, str):
        raise ValueError("PingCode returned an invalid work item title")
    title = redact_text(" ".join(title_value.split())).strip()[:500]
    if not title:
        raise ValueError("PingCode returned an empty work item title")
    identifier_value = payload.get("identifier")
    identifier = (
        _safe_id(identifier_value, kind="work item identifier")
        if identifier_value is not None
        else None
    )
    description = _bounded_remote_text(payload.get("description"), limit=100_000)
    metadata = [
        line
        for line in (
            f"- PingCode ID: `{identifier}`" if identifier is not None else None,
            _metadata_line("Type", _reference(payload.get("type"), kind="work item type")),
            _metadata_line("State", _reference(payload.get("state"), kind="work item state")),
            _metadata_line("Priority", _reference(payload.get("priority"), kind="priority")),
        )
        if line is not None
    ]
    sections = {
        "title": f"# Title\n\n{title}",
        "description": f"# Description\n\n{description}" if description else "",
        "metadata": "# Metadata\n\n" + "\n".join(metadata),
    }
    if section is not None:
        requested = section.strip().casefold()
        aliases = {
            "title": "title",
            "标题": "title",
            "description": "description",
            "描述": "description",
            "metadata": "metadata",
            "元数据": "metadata",
        }
        selected = aliases.get(requested)
        if selected is None:
            raise _source_error(
                "RESOURCE_NOT_FOUND",
                "the requested PingCode requirement section is unavailable",
                "select title, description, or metadata",
            )
        content = sections[selected]
        if not content:
            raise _source_error(
                "RESOURCE_NOT_FOUND",
                "the requested PingCode requirement section is empty",
                "select a non-empty title, description, or metadata section",
            )
        return content, section
    content = "\n\n".join(value for value in sections.values() if value)
    if len(content.encode("utf-8")) > MAX_SOURCE_BYTES:
        raise _source_error(
            "VALIDATION_FAILED",
            "the PingCode requirement exceeds the 1 MiB source limit",
            "select one bounded requirement section",
        )
    return content, identifier or _safe_id(payload.get("id"), kind="work item")


def _mapped_remote_error(exc: PingCodeError) -> str:
    if exc.code is QaErrorCode.RESOURCE_NOT_FOUND:
        return "RESOURCE_NOT_FOUND"
    if exc.code in {
        QaErrorCode.AUTH_REQUIRED,
        QaErrorCode.AUTH_EXPIRED,
        QaErrorCode.PERMISSION_DENIED,
    }:
        return "PERMISSION_DENIED"
    return "UNSUPPORTED_SOURCE"


class PingCodeRequirementReaderV2:
    def __init__(
        self,
        context: RuntimeContext,
        credential_store: CredentialStore,
        *,
        gateway_factory: GatewayFactory = HttpPingCodeRequirementGateway,
    ) -> None:
        self.context = context
        self.credential_store = credential_store
        self.gateway_factory = gateway_factory

    async def read(self, work_item_id: str, section: str | None) -> RequirementSource:
        if STABLE_WORK_ITEM_REFERENCE.fullmatch(work_item_id) is None:
            raise _source_error(
                "VALIDATION_FAILED",
                "PingCode requirement identity is invalid",
                "use a stable internal ID or display identifier",
            )
        try:
            config = pingcode_local_config(self.context)
        except ConfigV2Error as exc:
            raise _source_error(
                "UNSUPPORTED_SOURCE",
                "the PingCode requirement configuration is unavailable",
                "initialize or repair the selected workspace config v2",
            ) from exc
        if not self.credential_store.available():
            raise _source_error(
                "PERMISSION_DENIED",
                "the configured OS Keychain is unavailable",
                "unlock or configure the OS Keychain and retry",
            )
        try:
            credentials = self.credential_store.load_credentials(config.credential_alias)
        except TokenStoreError as exc:
            raise _source_error(
                "PERMISSION_DENIED",
                "the configured credential entry could not be read safely",
                "replace the exact configured credential alias in the OS Keychain",
            ) from exc
        if credentials is None:
            raise _source_error(
                "PERMISSION_DENIED",
                "the configured PingCode credential alias has no stored credentials",
                "store Client Credentials under the exact configured alias",
            )
        try:
            gateway = self.gateway_factory(config.base_url)
        except (TypeError, ValueError) as exc:
            raise _source_error(
                "UNSUPPORTED_SOURCE",
                "the configured PingCode endpoint cannot be used safely",
                "configure a valid HTTPS PingCode API base URL without credentials",
            ) from exc
        try:
            token = await gateway.issue_access_token(credentials)
            remote_id = work_item_id
            if INTERNAL_WORK_ITEM_ID.fullmatch(work_item_id) is None:
                values = await gateway.search_work_items(
                    token.access_token,
                    config.project_id,
                    work_item_id,
                )
                matches = [
                    value
                    for value in values
                    if isinstance(value.get("identifier"), str)
                    and value["identifier"].casefold() == work_item_id.casefold()
                    and _project_id(value.get("project")) == config.project_id
                ]
                if not matches:
                    raise _source_error(
                        "RESOURCE_NOT_FOUND",
                        "the PingCode requirement was not found in the configured project",
                        "select an exact work item identifier from the configured project",
                    )
                if len(matches) > 1:
                    raise _source_error(
                        "RESOURCE_NOT_FOUND",
                        "the PingCode requirement identifier is ambiguous",
                        "select the verified internal PingCode work item ID",
                    )
                remote_id = _safe_id(matches[0].get("id"), kind="work item")
            payload = await gateway.get_work_item(token.access_token, remote_id)
            payload_id = _safe_id(payload.get("id"), kind="work item")
            if payload_id != remote_id:
                raise ValueError("PingCode returned a mismatched work item ID")
            if _project_id(payload.get("project")) != config.project_id:
                raise _source_error(
                    "PERMISSION_DENIED",
                    "the selected PingCode requirement is outside the configured project",
                    "select a work item from the configured project allowlist",
                )
            type_id, _ = _reference(payload.get("type"), kind="work item type")
            if (
                config.requirement_work_item_type_id is not None
                and type_id != config.requirement_work_item_type_id
            ):
                raise _source_error(
                    "RESOURCE_NOT_FOUND",
                    "the selected work item is not the configured requirement type",
                    "select a work item with the configured requirement_work_item_type_id",
                )
            content, reference = _render_content(payload, section)
        except RequirementSourceError:
            raise
        except TokenIssueError as exc:
            raise _source_error(
                "PERMISSION_DENIED" if exc.invalid_credentials else "UNSUPPORTED_SOURCE",
                "PingCode Client Credentials authentication failed"
                if exc.invalid_credentials
                else "the PingCode authentication service could not be verified",
                "replace the configured Client Credentials and retry"
                if exc.invalid_credentials
                else "retry the read-only requirement request after PingCode recovers",
            ) from exc
        except PingCodeError as exc:
            code = _mapped_remote_error(exc)
            messages = {
                "RESOURCE_NOT_FOUND": "the selected PingCode requirement was not found",
                "PERMISSION_DENIED": (
                    "the enterprise application cannot read the selected requirement"
                ),
                "UNSUPPORTED_SOURCE": "the PingCode requirement request failed",
            }
            recoveries = {
                "RESOURCE_NOT_FOUND": "select an existing work item in the configured project",
                "PERMISSION_DENIED": (
                    "grant the application read access to the configured project"
                ),
                "UNSUPPORTED_SOURCE": (
                    "retry the read-only requirement request after PingCode recovers"
                ),
            }
            raise _source_error(code, messages[code], recoveries[code]) from exc
        except (TypeError, ValueError) as exc:
            raise _source_error(
                "UNSUPPORTED_SOURCE",
                "PingCode returned an invalid requirement response",
                "retry after verifying the PingCode work item contract",
            ) from exc
        finally:
            await gateway.close()
        return RequirementSource(
            source_id="source-v2.reader-placeholder",
            source_type="pingcode_work_item",
            content=content,
            fingerprint=hashlib.sha256(content.encode("utf-8")).hexdigest(),
            locator=work_item_id,
            reference=reference,
        )

