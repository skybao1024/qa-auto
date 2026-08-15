from __future__ import annotations

from typing import Protocol

import keyring
from keyring.errors import KeyringError
from pydantic import SecretStr

from qa_auto.auth.tokens import AccessToken, ClientCredentials


class TokenStoreError(RuntimeError):
    pass


class CredentialStore(Protocol):
    def save_credentials(self, connection_id: str, credentials: ClientCredentials) -> str: ...

    def load_credentials(self, connection_id: str) -> ClientCredentials | None: ...

    def save_access_token(self, connection_id: str, token: AccessToken) -> str: ...

    def load_access_token(self, connection_id: str) -> AccessToken | None: ...

    def delete(self, connection_id: str) -> None: ...

    def available(self) -> bool: ...


class KeyringCredentialStore:
    def __init__(self, service_name: str = "qa-auto.pingcode") -> None:
        self.service_name = service_name

    def _account(self, connection_id: str, value_type: str) -> str:
        return f"{connection_id}:{value_type}"

    def save_credentials(self, connection_id: str, credentials: ClientCredentials) -> str:
        try:
            keyring.set_password(
                self.service_name,
                self._account(connection_id, "client-id"),
                credentials.client_id,
            )
            keyring.set_password(
                self.service_name,
                self._account(connection_id, "client-secret"),
                credentials.client_secret.get_secret_value(),
            )
        except KeyringError as exc:
            raise TokenStoreError("OS Keychain rejected the credential operation") from exc
        return f"keyring://{self.service_name}/{connection_id}"

    def load_credentials(self, connection_id: str) -> ClientCredentials | None:
        try:
            client_id = keyring.get_password(
                self.service_name, self._account(connection_id, "client-id")
            )
            client_secret = keyring.get_password(
                self.service_name, self._account(connection_id, "client-secret")
            )
        except KeyringError as exc:
            raise TokenStoreError("OS Keychain rejected the credential operation") from exc
        if client_id is None or client_secret is None:
            return None
        return ClientCredentials(
            client_id=client_id,
            client_secret=SecretStr(client_secret),
        )

    def save_access_token(self, connection_id: str, token: AccessToken) -> str:
        try:
            keyring.set_password(
                self.service_name,
                self._account(connection_id, "access-token"),
                token.access_token.get_secret_value(),
            )
        except KeyringError as exc:
            raise TokenStoreError("OS Keychain rejected the token operation") from exc
        return f"keyring://{self.service_name}/{connection_id}"

    def load_access_token(self, connection_id: str) -> AccessToken | None:
        try:
            access = keyring.get_password(
                self.service_name, self._account(connection_id, "access-token")
            )
        except KeyringError as exc:
            raise TokenStoreError("OS Keychain rejected the token operation") from exc
        return AccessToken(access_token=SecretStr(access)) if access is not None else None

    def delete(self, connection_id: str) -> None:
        for value_type in ("client-id", "client-secret", "access-token", "access", "refresh"):
            try:
                keyring.delete_password(self.service_name, self._account(connection_id, value_type))
            except keyring.errors.PasswordDeleteError:
                continue
            except KeyringError as exc:
                raise TokenStoreError("OS Keychain rejected the token operation") from exc

    def available(self) -> bool:
        try:
            backend = keyring.get_keyring()
            return backend.priority > 0
        except (KeyringError, RuntimeError):
            return False


class MemoryCredentialStore:
    """Test-only store; never select this in production configuration."""

    def __init__(self) -> None:
        self._credentials: dict[str, ClientCredentials] = {}
        self._tokens: dict[str, AccessToken] = {}

    def save_credentials(self, connection_id: str, credentials: ClientCredentials) -> str:
        self._credentials[connection_id] = credentials
        return f"memory://{connection_id}"

    def load_credentials(self, connection_id: str) -> ClientCredentials | None:
        return self._credentials.get(connection_id)

    def save_access_token(self, connection_id: str, token: AccessToken) -> str:
        self._tokens[connection_id] = token
        return f"memory://{connection_id}"

    def load_access_token(self, connection_id: str) -> AccessToken | None:
        return self._tokens.get(connection_id)

    def delete(self, connection_id: str) -> None:
        self._credentials.pop(connection_id, None)
        self._tokens.pop(connection_id, None)

    def available(self) -> bool:
        return True
