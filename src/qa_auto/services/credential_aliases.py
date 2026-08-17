from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict

from qa_auto.auth.keychain import CredentialStore, TokenStoreError, validate_credential_alias
from qa_auto.auth.tokens import ClientCredentials


class CredentialAliasState(StrEnum):
    KEYCHAIN_UNAVAILABLE = "keychain_unavailable"
    MISSING = "missing"
    CREDENTIALS_ONLY = "credentials_only"
    AUTH_MATERIAL_READY = "auth_material_ready"


class CredentialAliasStatus(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    alias: str
    state: CredentialAliasState
    backend_available: bool
    credentials_present: bool
    access_token_present: bool
    secret_values_returned: Literal[0] = 0


class CredentialAliasServiceError(ValueError):
    def __init__(self, code: str, message: str, *, recovery: str) -> None:
        super().__init__(f"{code}: {message} Recovery: {recovery}")
        self.code = code
        self.message = message
        self.recovery = recovery


class CredentialAliasService:
    def __init__(self, store: CredentialStore) -> None:
        self.store = store

    @staticmethod
    def _alias(value: str) -> str:
        try:
            return validate_credential_alias(value)
        except TokenStoreError as exc:
            raise CredentialAliasServiceError(
                exc.code,
                "credential alias does not satisfy the config v2 contract",
                recovery="use the exact non-secret alias configured in qa-auto.yaml",
            ) from exc

    def status(self, alias: str) -> CredentialAliasStatus:
        resolved = self._alias(alias)
        if not self.store.available():
            return CredentialAliasStatus(
                alias=resolved,
                state=CredentialAliasState.KEYCHAIN_UNAVAILABLE,
                backend_available=False,
                credentials_present=False,
                access_token_present=False,
            )
        try:
            credentials_present = self.store.has_credentials(resolved)
            token_present = self.store.has_access_token(resolved)
        except TokenStoreError as exc:
            raise CredentialAliasServiceError(
                exc.code,
                "the OS Keychain credential entry could not be read safely",
                recovery="unlock the Keychain or replace the configured credential alias",
            ) from exc
        if not credentials_present:
            state = CredentialAliasState.MISSING
        elif token_present:
            state = CredentialAliasState.AUTH_MATERIAL_READY
        else:
            state = CredentialAliasState.CREDENTIALS_ONLY
        return CredentialAliasStatus(
            alias=resolved,
            state=state,
            backend_available=True,
            credentials_present=credentials_present,
            access_token_present=token_present,
        )

    def save(
        self,
        alias: str,
        credentials: ClientCredentials,
        *,
        confirmed: bool,
    ) -> CredentialAliasStatus:
        resolved = self._alias(alias)
        if not confirmed:
            raise CredentialAliasServiceError(
                "AUTHORIZATION_REQUIRED",
                "saving credentials requires explicit confirmation",
                recovery="confirm the exact credential alias and retry",
            )
        if not self.store.available():
            raise CredentialAliasServiceError(
                "KEYCHAIN_UNAVAILABLE",
                "the OS Keychain backend is unavailable",
                recovery="unlock or configure the OS Keychain and retry",
            )
        try:
            self.store.delete_access_token(resolved)
            self.store.save_credentials(resolved, credentials)
        except TokenStoreError as exc:
            raise CredentialAliasServiceError(
                exc.code,
                "the OS Keychain credential entry could not be updated safely",
                recovery="unlock the Keychain and retry the explicit credential update",
            ) from exc
        return self.status(resolved)

    def delete(
        self,
        alias: str,
        *,
        confirmed_alias: str,
    ) -> CredentialAliasStatus:
        resolved = self._alias(alias)
        if confirmed_alias != resolved:
            raise CredentialAliasServiceError(
                "SCOPE_MISMATCH",
                "credential deletion confirmation does not match the configured alias",
                recovery="review and confirm the exact credential alias",
            )
        if not self.store.available():
            raise CredentialAliasServiceError(
                "KEYCHAIN_UNAVAILABLE",
                "the OS Keychain backend is unavailable",
                recovery="unlock or configure the OS Keychain and retry",
            )
        try:
            self.store.delete(resolved)
        except TokenStoreError as exc:
            raise CredentialAliasServiceError(
                exc.code,
                "the OS Keychain credential entry could not be deleted safely",
                recovery="unlock the Keychain and retry the exact alias deletion",
            ) from exc
        return self.status(resolved)
