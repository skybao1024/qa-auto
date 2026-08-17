from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, Protocol
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from qa_auto.auth.client_credentials import PingCodeClientCredentialsIssuer, TokenIssueError
from qa_auto.auth.keychain import CredentialStore, TokenStoreError
from qa_auto.auth.tokens import AccessToken, ClientCredentials
from qa_auto.config_v2 import ConfigV2Error, pingcode_local_config
from qa_auto.domain.models import QaErrorCode
from qa_auto.pingcode.client import PingCodeClient
from qa_auto.pingcode.errors import PingCodeError
from qa_auto.pingcode.schemas import ProjectReference
from qa_auto.runtime import RuntimeContext

Sleep = Callable[[float], Awaitable[None]]


class PingCodeConnectionState(StrEnum):
    CONNECTED = "connected"
    AUTH_REQUIRED = "auth_required"
    PERMISSION_DENIED = "permission_denied"
    RESOURCE_NOT_FOUND = "resource_not_found"
    REMOTE_ERROR = "remote_error"


class PingCodeConnectionDiagnostic(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str
    message: str
    recoverable: bool
    recovery: str


class PingCodeConnectionResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    state: PingCodeConnectionState
    principal_type: Literal["enterprise_application"] = "enterprise_application"
    project_visible: bool
    scopes: tuple[str, ...] = ()
    diagnostics: tuple[PingCodeConnectionDiagnostic, ...] = ()
    pingcode_network_requests: int = Field(default=0, ge=0)
    pingcode_writes: Literal[0] = 0
    keychain_writes: Literal[0] = 0
    secret_values_returned: Literal[0] = 0


@dataclass(frozen=True)
class PingCodeProjectResolution:
    """Internal project resolution; never serialize the canonical ID to a tester."""

    connection: PingCodeConnectionResult
    project_id: str | None = None


class PingCodeConnectionGateway(Protocol):
    @property
    def network_requests(self) -> int: ...

    async def issue_access_token(self, credentials: ClientCredentials) -> AccessToken: ...

    async def list_projects(self, access_token: SecretStr) -> tuple[ProjectReference, ...]: ...

    async def close(self) -> None: ...


class HttpPingCodeConnectionGateway:
    """Use only the two read-only PingCode operations verified by the Phase 0 contract."""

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
        self._network_requests = 0

        async def count_request(request: httpx.Request) -> None:
            del request
            self._network_requests += 1

        self._request_hook = count_request
        self._client.event_hooks.setdefault("request", []).append(self._request_hook)

    @property
    def network_requests(self) -> int:
        return self._network_requests

    async def issue_access_token(self, credentials: ClientCredentials) -> AccessToken:
        return await self._issuer.issue(credentials)

    async def list_projects(self, access_token: SecretStr) -> tuple[ProjectReference, ...]:
        options: dict[str, object] = {
            "client": self._client,
            "max_attempts": self._max_attempts,
        }
        if self._sleep is not None:
            options["sleep"] = self._sleep
        client = PingCodeClient(access_token, **options)  # type: ignore[arg-type]
        projects = [
            ProjectReference.model_validate(item)
            async for item in client.iter_pages("/v1/project/projects")
        ]
        return tuple(projects)

    async def close(self) -> None:
        request_hooks = self._client.event_hooks.get("request", [])
        if self._request_hook in request_hooks:
            request_hooks.remove(self._request_hook)
        await self._issuer.close()
        if self._owns_client:
            await self._client.aclose()


GatewayFactory = Callable[[str], PingCodeConnectionGateway]


def _diagnostic(
    code: str,
    message: str,
    *,
    recovery: str,
    recoverable: bool = True,
) -> PingCodeConnectionDiagnostic:
    return PingCodeConnectionDiagnostic(
        code=code,
        message=message,
        recoverable=recoverable,
        recovery=recovery,
    )


def _failure(
    code: QaErrorCode,
    message: str,
    *,
    recovery: str,
    network_requests: int = 0,
) -> PingCodeConnectionResult:
    state_by_code = {
        QaErrorCode.AUTH_REQUIRED: PingCodeConnectionState.AUTH_REQUIRED,
        QaErrorCode.PERMISSION_DENIED: PingCodeConnectionState.PERMISSION_DENIED,
        QaErrorCode.RESOURCE_NOT_FOUND: PingCodeConnectionState.RESOURCE_NOT_FOUND,
        QaErrorCode.REMOTE_ERROR: PingCodeConnectionState.REMOTE_ERROR,
    }
    stable_code = code if code in state_by_code else QaErrorCode.REMOTE_ERROR
    return PingCodeConnectionResult(
        state=state_by_code[stable_code],
        project_visible=False,
        pingcode_network_requests=network_requests,
        diagnostics=(
            _diagnostic(
                stable_code.value,
                message,
                recovery=recovery,
            ),
        ),
    )


def _mapped_remote_code(code: QaErrorCode) -> QaErrorCode:
    if code in {QaErrorCode.AUTH_REQUIRED, QaErrorCode.AUTH_EXPIRED}:
        return QaErrorCode.AUTH_REQUIRED
    if code is QaErrorCode.PERMISSION_DENIED:
        return QaErrorCode.PERMISSION_DENIED
    if code is QaErrorCode.RESOURCE_NOT_FOUND:
        return QaErrorCode.RESOURCE_NOT_FOUND
    return QaErrorCode.REMOTE_ERROR


def _observed_request_count(
    gateway: PingCodeConnectionGateway,
    attempted_operations: int,
) -> int:
    observed = getattr(gateway, "network_requests", attempted_operations)
    return observed if isinstance(observed, int) and observed >= 0 else attempted_operations


def _connected(*, network_requests: int) -> PingCodeConnectionResult:
    return PingCodeConnectionResult(
        state=PingCodeConnectionState.CONNECTED,
        project_visible=True,
        pingcode_network_requests=network_requests,
        diagnostics=(
            _diagnostic(
                "SCOPES_UNAVAILABLE",
                "PingCode does not return scope claims; project read visibility was verified",
                recovery=(
                    "use endpoint visibility and PingCode authorization responses as authority"
                ),
                recoverable=False,
            ),
        ),
    )


def _resolve_visible_project(
    projects: tuple[ProjectReference, ...],
    selector: str,
) -> ProjectReference | None:
    normalized = selector.strip().casefold()
    if not normalized:
        return None
    match_groups = (
        tuple(project for project in projects if project.id == selector.strip()),
        tuple(
            project
            for project in projects
            if project.identifier is not None
            and project.identifier.casefold() == normalized
        ),
        tuple(
            project
            for project in projects
            if project.name is not None and project.name.casefold() == normalized
        ),
    )
    for matches in match_groups:
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            return None
    return None


class PingCodeProjectResolver:
    """Resolve a tester-visible project code or name through read-only PingCode calls."""

    def __init__(
        self,
        base_url: str,
        credential_alias: str,
        credential_store: CredentialStore,
        *,
        gateway_factory: GatewayFactory = HttpPingCodeConnectionGateway,
    ) -> None:
        self.base_url = base_url
        self.credential_alias = credential_alias
        self.credential_store = credential_store
        self.gateway_factory = gateway_factory

    async def resolve(self, selector: str) -> PingCodeProjectResolution:
        if not self.credential_store.available():
            return PingCodeProjectResolution(
                _failure(
                    QaErrorCode.AUTH_REQUIRED,
                    "the configured OS Keychain is unavailable",
                    recovery="unlock or configure the OS Keychain and retry",
                )
            )
        try:
            credentials = self.credential_store.load_credentials(self.credential_alias)
        except TokenStoreError:
            return PingCodeProjectResolution(
                _failure(
                    QaErrorCode.AUTH_REQUIRED,
                    "the configured credential entry could not be read safely",
                    recovery="replace the exact configured credential alias in the OS Keychain",
                )
            )
        if credentials is None:
            return PingCodeProjectResolution(
                _failure(
                    QaErrorCode.AUTH_REQUIRED,
                    "the configured PingCode credential alias has no stored credentials",
                    recovery="store Client Credentials under the exact configured alias",
                )
            )

        try:
            gateway = self.gateway_factory(self.base_url)
        except (TypeError, ValueError):
            return PingCodeProjectResolution(
                _failure(
                    QaErrorCode.REMOTE_ERROR,
                    "the configured PingCode endpoint cannot be used safely",
                    recovery=(
                        "configure a valid HTTPS PingCode API base URL without credentials"
                    ),
                )
            )
        attempted_operations = 0
        try:
            attempted_operations = 1
            access_token = await gateway.issue_access_token(credentials)
            attempted_operations = 2
            projects = await gateway.list_projects(access_token.access_token)
        except TokenIssueError as exc:
            code = (
                QaErrorCode.AUTH_REQUIRED
                if exc.invalid_credentials
                else QaErrorCode.REMOTE_ERROR
            )
            return PingCodeProjectResolution(
                _failure(
                    code,
                    "PingCode Client Credentials authentication failed"
                    if exc.invalid_credentials
                    else "the PingCode authentication service could not be verified",
                    recovery="replace the configured Client Credentials and retry"
                    if exc.invalid_credentials
                    else "retry the read-only connection check after PingCode recovers",
                    network_requests=_observed_request_count(
                        gateway, attempted_operations
                    ),
                )
            )
        except PingCodeError as exc:
            code = _mapped_remote_code(exc.code)
            messages = {
                QaErrorCode.AUTH_REQUIRED: "PingCode rejected or expired the enterprise token",
                QaErrorCode.PERMISSION_DENIED: (
                    "the enterprise application cannot list visible PingCode projects"
                ),
                QaErrorCode.RESOURCE_NOT_FOUND: "the PingCode project API was not found",
                QaErrorCode.REMOTE_ERROR: "the PingCode project visibility check failed",
            }
            recoveries = {
                QaErrorCode.AUTH_REQUIRED: (
                    "replace the configured Client Credentials and retry"
                ),
                QaErrorCode.PERMISSION_DENIED: (
                    "grant the application read access to the configured project"
                ),
                QaErrorCode.RESOURCE_NOT_FOUND: (
                    "verify the configured PingCode base URL and project availability"
                ),
                QaErrorCode.REMOTE_ERROR: (
                    "retry the read-only connection check after PingCode recovers"
                ),
            }
            return PingCodeProjectResolution(
                _failure(
                    code,
                    messages[code],
                    recovery=recoveries[code],
                    network_requests=_observed_request_count(
                        gateway, attempted_operations
                    ),
                )
            )
        except (TypeError, ValueError, ValidationError):
            return PingCodeProjectResolution(
                _failure(
                    QaErrorCode.REMOTE_ERROR,
                    "PingCode returned an invalid project visibility response",
                    recovery="retry after verifying the PingCode API contract",
                    network_requests=_observed_request_count(
                        gateway, attempted_operations
                    ),
                )
            )
        finally:
            await gateway.close()

        project = _resolve_visible_project(projects, selector)
        if project is None:
            return PingCodeProjectResolution(
                _failure(
                    QaErrorCode.RESOURCE_NOT_FOUND,
                    "the requested PingCode project code or name is not uniquely visible",
                    recovery=(
                        "verify the project code and grant the application project read access"
                    ),
                    network_requests=_observed_request_count(
                        gateway, attempted_operations
                    ),
                )
            )
        return PingCodeProjectResolution(
            _connected(
                network_requests=_observed_request_count(gateway, attempted_operations)
            ),
            project_id=project.id,
        )


class PingCodeConnectionService:
    def __init__(
        self,
        context: RuntimeContext,
        credential_store: CredentialStore,
        *,
        gateway_factory: GatewayFactory = HttpPingCodeConnectionGateway,
    ) -> None:
        self.context = context
        self.credential_store = credential_store
        self.gateway_factory = gateway_factory

    async def check(self) -> PingCodeConnectionResult:
        try:
            config = pingcode_local_config(self.context)
        except ConfigV2Error as exc:
            code = (
                QaErrorCode.RESOURCE_NOT_FOUND
                if exc.code == "CONFIG_NOT_FOUND"
                else QaErrorCode.REMOTE_ERROR
            )
            return _failure(
                code,
                "the PingCode connection configuration is unavailable",
                recovery="initialize or repair the selected workspace config v2",
            )

        resolution = await PingCodeProjectResolver(
            config.base_url,
            config.credential_alias,
            self.credential_store,
            gateway_factory=self.gateway_factory,
        ).resolve(config.project_id)
        return resolution.connection
