from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Protocol

from qa_auto.auth.client_credentials import TokenIssueError
from qa_auto.auth.keychain import CredentialStore
from qa_auto.auth.tokens import AccessToken, ClientCredentials
from qa_auto.domain.models import AuthMode, ConnectionMetadata, ConnectionState, ConnectionStatus
from qa_auto.storage.database import Database

TOKEN_RENEWAL_SKEW = timedelta(minutes=5)


class ClientCredentialsIssuer(Protocol):
    async def issue(self, credentials: ClientCredentials) -> AccessToken: ...


class ConnectionManager:
    def __init__(self, database: Database, credential_store: CredentialStore) -> None:
        self.database = database
        self.credential_store = credential_store

    def connect(
        self,
        connection_id: str,
        credentials: ClientCredentials,
        access_token: AccessToken,
        *,
        tenant_id: str | None = None,
        scopes: list[str] | None = None,
    ) -> ConnectionMetadata:
        keychain_ref = self.credential_store.save_credentials(connection_id, credentials)
        try:
            self.credential_store.save_access_token(connection_id, access_token)
        except Exception:
            self.credential_store.delete(connection_id)
            raise
        metadata = ConnectionMetadata(
            connection_id=connection_id,
            auth_mode=AuthMode.CLIENT_CREDENTIALS,
            principal_type="enterprise_application",
            tenant_id=tenant_id,
            scopes=scopes or [],
            expires_at=access_token.expires_at,
            keychain_ref=keychain_ref,
            state=ConnectionState.CONNECTED,
        )
        self.database.save_connection(metadata)
        return metadata

    def status(self, connection_id: str) -> ConnectionStatus:
        metadata = self.database.get_connection(connection_id)
        if metadata is None:
            return ConnectionStatus(state=ConnectionState.DISCONNECTED)
        credentials = self.credential_store.load_credentials(connection_id)
        access_token = self.credential_store.load_access_token(connection_id)
        state = metadata.state
        if state is ConnectionState.REVOKED:
            pass
        elif credentials is None:
            state = ConnectionState.CREDENTIALS_REQUIRED
        elif access_token is None:
            state = ConnectionState.RENEWAL_REQUIRED
        elif metadata.expires_at and metadata.expires_at <= datetime.now(UTC) + TOKEN_RENEWAL_SKEW:
            state = ConnectionState.RENEWAL_REQUIRED
        return ConnectionStatus(
            state=state,
            auth_mode=metadata.auth_mode,
            principal_type=metadata.principal_type,
            tenant_id=metadata.tenant_id,
            scopes=metadata.scopes,
            expires_at=metadata.expires_at,
            credentials_required=state
            in {
                ConnectionState.CREDENTIALS_REQUIRED,
                ConnectionState.REAUTH_REQUIRED,
                ConnectionState.REVOKED,
            },
        )

    def access_token(self, connection_id: str) -> str | None:
        token = self.credential_store.load_access_token(connection_id)
        return token.access_token.get_secret_value() if token else None

    async def renew(
        self, connection_id: str, issuer: ClientCredentialsIssuer
    ) -> ConnectionMetadata:
        metadata = self.database.get_connection(connection_id)
        credentials = self.credential_store.load_credentials(connection_id)
        if metadata is None or credentials is None:
            if metadata is not None:
                metadata.state = ConnectionState.CREDENTIALS_REQUIRED
                metadata.updated_at = datetime.now(UTC)
                self.database.save_connection(metadata)
            raise TokenIssueError("PingCode client credentials are required")
        try:
            access_token = await issuer.issue(credentials)
        except TokenIssueError as exc:
            metadata.state = (
                ConnectionState.CREDENTIALS_REQUIRED
                if exc.invalid_credentials
                else ConnectionState.RENEWAL_REQUIRED
            )
            metadata.updated_at = datetime.now(UTC)
            self.database.save_connection(metadata)
            raise
        metadata.keychain_ref = self.credential_store.save_access_token(connection_id, access_token)
        metadata.expires_at = access_token.expires_at
        metadata.state = ConnectionState.CONNECTED
        metadata.updated_at = datetime.now(UTC)
        self.database.save_connection(metadata)
        return metadata

    def disconnect(self, connection_id: str) -> None:
        self.credential_store.delete(connection_id)
        metadata = self.database.get_connection(connection_id)
        if metadata:
            metadata.state = ConnectionState.REVOKED
            metadata.updated_at = datetime.now(UTC)
            self.database.save_connection(metadata)
