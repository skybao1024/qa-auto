from __future__ import annotations

import json
import re
from typing import Protocol

import keyring
from keyring.errors import KeyringError
from pydantic import SecretStr

from qa_auto.auth.tokens import AccessToken, ClientCredentials


class TokenStoreError(RuntimeError):
    def __init__(self, message: str, *, code: str = "KEYCHAIN_OPERATION_FAILED") -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


CREDENTIAL_ALIAS_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def validate_credential_alias(alias: str) -> str:
    if CREDENTIAL_ALIAS_PATTERN.fullmatch(alias) is None:
        raise TokenStoreError(
            "credential alias must be a stable non-secret identifier",
            code="VALIDATION_FAILED",
        )
    return alias


class CredentialStore(Protocol):
    def save_credentials(self, connection_id: str, credentials: ClientCredentials) -> str: ...

    def load_credentials(self, connection_id: str) -> ClientCredentials | None: ...

    def save_access_token(self, connection_id: str, token: AccessToken) -> str: ...

    def load_access_token(self, connection_id: str) -> AccessToken | None: ...

    def has_credentials(self, connection_id: str) -> bool: ...

    def has_access_token(self, connection_id: str) -> bool: ...

    def delete_access_token(self, connection_id: str) -> None: ...

    def delete(self, connection_id: str) -> None: ...

    def available(self) -> bool: ...


class KeyringCredentialStore:
    def __init__(self, service_name: str = "qa-auto.pingcode") -> None:
        self.service_name = service_name

    def _account(self, connection_id: str, value_type: str) -> str:
        return f"{validate_credential_alias(connection_id)}:{value_type}"

    def _delete_value(self, connection_id: str, value_type: str) -> None:
        try:
            keyring.delete_password(self.service_name, self._account(connection_id, value_type))
        except keyring.errors.PasswordDeleteError:
            return
        except KeyringError as exc:
            raise TokenStoreError("OS Keychain rejected the delete operation") from exc

    def save_credentials(self, connection_id: str, credentials: ClientCredentials) -> str:
        payload = json.dumps(
            {
                "version": 2,
                "client_id": credentials.client_id,
                "client_secret": credentials.client_secret.get_secret_value(),
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        try:
            keyring.set_password(
                self.service_name,
                self._account(connection_id, "client-credentials-v2"),
                payload,
            )
        except KeyringError as exc:
            raise TokenStoreError("OS Keychain rejected the credential operation") from exc
        return f"keyring://{self.service_name}/{connection_id}"

    def load_credentials(self, connection_id: str) -> ClientCredentials | None:
        try:
            payload = keyring.get_password(
                self.service_name, self._account(connection_id, "client-credentials-v2")
            )
            if payload is not None:
                try:
                    value = json.loads(payload)
                    if not isinstance(value, dict) or value.get("version") != 2:
                        raise ValueError
                    client_id = value["client_id"]
                    client_secret = value["client_secret"]
                    if not isinstance(client_id, str) or not isinstance(client_secret, str):
                        raise ValueError
                    return ClientCredentials(
                        client_id=client_id,
                        client_secret=SecretStr(client_secret),
                    )
                except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                    raise TokenStoreError(
                        "OS Keychain contains an invalid QA Auto credential entry",
                        code="CREDENTIAL_ENTRY_INVALID",
                    ) from exc
            client_id = keyring.get_password(
                self.service_name, self._account(connection_id, "client-id")
            )
            client_secret = keyring.get_password(
                self.service_name, self._account(connection_id, "client-secret")
            )
        except KeyringError as exc:
            raise TokenStoreError("OS Keychain rejected the credential operation") from exc
        if client_id is None and client_secret is None:
            return None
        if client_id is None or client_secret is None:
            raise TokenStoreError(
                "OS Keychain contains an incomplete legacy credential entry",
                code="CREDENTIAL_ENTRY_INVALID",
            )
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
        if access is None:
            return None
        if not access:
            raise TokenStoreError(
                "OS Keychain contains an invalid QA Auto access token entry",
                code="CREDENTIAL_ENTRY_INVALID",
            )
        return AccessToken(access_token=SecretStr(access))

    def has_credentials(self, connection_id: str) -> bool:
        return self.load_credentials(connection_id) is not None

    def has_access_token(self, connection_id: str) -> bool:
        return self.load_access_token(connection_id) is not None

    def delete_access_token(self, connection_id: str) -> None:
        for value_type in ("access-token", "access", "refresh"):
            self._delete_value(connection_id, value_type)

    def delete(self, connection_id: str) -> None:
        for value_type in (
            "client-credentials-v2",
            "client-id",
            "client-secret",
            "access-token",
            "access",
            "refresh",
        ):
            self._delete_value(connection_id, value_type)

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
        alias = validate_credential_alias(connection_id)
        self._credentials[alias] = credentials
        return f"memory://{alias}"

    def load_credentials(self, connection_id: str) -> ClientCredentials | None:
        return self._credentials.get(validate_credential_alias(connection_id))

    def save_access_token(self, connection_id: str, token: AccessToken) -> str:
        alias = validate_credential_alias(connection_id)
        self._tokens[alias] = token
        return f"memory://{alias}"

    def load_access_token(self, connection_id: str) -> AccessToken | None:
        return self._tokens.get(validate_credential_alias(connection_id))

    def has_credentials(self, connection_id: str) -> bool:
        return self.load_credentials(connection_id) is not None

    def has_access_token(self, connection_id: str) -> bool:
        return self.load_access_token(connection_id) is not None

    def delete_access_token(self, connection_id: str) -> None:
        self._tokens.pop(validate_credential_alias(connection_id), None)

    def delete(self, connection_id: str) -> None:
        alias = validate_credential_alias(connection_id)
        self._credentials.pop(alias, None)
        self._tokens.pop(alias, None)

    def available(self) -> bool:
        return True
