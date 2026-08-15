from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class QaErrorCode(StrEnum):
    AUTH_REQUIRED = "AUTH_REQUIRED"
    AUTH_EXPIRED = "AUTH_EXPIRED"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    RESOURCE_NOT_FOUND = "RESOURCE_NOT_FOUND"
    VALIDATION_FAILED = "VALIDATION_FAILED"
    RATE_LIMITED = "RATE_LIMITED"
    REMOTE_CONFLICT = "REMOTE_CONFLICT"
    RUNNER_UNAVAILABLE = "RUNNER_UNAVAILABLE"
    TEST_EXECUTION_FAILED = "TEST_EXECUTION_FAILED"
    ARTIFACT_UPLOAD_FAILED = "ARTIFACT_UPLOAD_FAILED"
    PARTIAL_SYNC = "PARTIAL_SYNC"
    REMOTE_ERROR = "REMOTE_ERROR"


class ConnectionState(StrEnum):
    DISCONNECTED = "disconnected"
    CONNECTED = "connected"
    RENEWAL_REQUIRED = "renewal_required"
    CREDENTIALS_REQUIRED = "credentials_required"
    REAUTH_REQUIRED = "reauth_required"
    REVOKED = "revoked"


class AuthMode(StrEnum):
    CLIENT_CREDENTIALS = "client_credentials"


class ConnectionMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connection_id: str = Field(min_length=1)
    auth_mode: AuthMode = AuthMode.CLIENT_CREDENTIALS
    principal_type: str = "enterprise_application"
    tenant_id: str | None = None
    scopes: list[str] = Field(default_factory=list)
    expires_at: datetime | None = None
    keychain_ref: str
    state: ConnectionState = ConnectionState.DISCONNECTED
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class ConnectionStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: ConnectionState
    auth_mode: AuthMode = AuthMode.CLIENT_CREDENTIALS
    principal_type: str = "enterprise_application"
    tenant_id: str | None = None
    scopes: list[str] = Field(default_factory=list)
    expires_at: datetime | None = None
    credentials_required: bool = False


class RemoteReference(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    name: str | None = None
    identifier: str | None = None
    url: str | None = None


class TestContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    projects: list[RemoteReference]
    libraries: list[RemoteReference]
    selected_project_id: str | None = None
    selected_library_id: str | None = None
