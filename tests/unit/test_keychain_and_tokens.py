from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import httpx
import pytest
from keyring.errors import KeyringError, PasswordDeleteError
from pydantic import SecretStr

import qa_auto.auth.keychain as keychain_module
from qa_auto.auth.client_credentials import PingCodeClientCredentialsIssuer, TokenIssueError
from qa_auto.auth.keychain import KeyringCredentialStore, TokenStoreError
from qa_auto.auth.tokens import AccessToken, ClientCredentials


def test_access_token_parses_client_credentials_response_without_exposing_repr() -> None:
    before = datetime.now(UTC)

    token = AccessToken.from_client_credentials_response(
        {
            "access_token": "access-value",
            "token_type": "Bearer",
            "expires_in": 60,
        }
    )

    assert token.access_token.get_secret_value() == "access-value"
    assert token.expires_at is not None and token.expires_at > before
    assert "access-value" not in repr(token)


def test_keyring_store_round_trip_and_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    values: dict[tuple[str, str], str] = {}

    def set_password(service: str, account: str, value: str) -> None:
        values[(service, account)] = value

    def get_password(service: str, account: str) -> str | None:
        return values.get((service, account))

    def delete_password(service: str, account: str) -> None:
        if (service, account) not in values:
            raise PasswordDeleteError("missing")
        values.pop((service, account))

    monkeypatch.setattr(keychain_module.keyring, "set_password", set_password)
    monkeypatch.setattr(keychain_module.keyring, "get_password", get_password)
    monkeypatch.setattr(keychain_module.keyring, "delete_password", delete_password)
    store = KeyringCredentialStore("test-service")
    credentials = ClientCredentials(
        client_id="client-id",
        client_secret=SecretStr("client-secret-value"),
    )
    token = AccessToken(access_token=SecretStr("access-value"))

    reference = store.save_credentials("connection", credentials)
    store.save_access_token("connection", token)
    loaded_credentials = store.load_credentials("connection")
    loaded_token = store.load_access_token("connection")
    store.delete("connection")
    store.delete("connection")

    assert reference == "keyring://test-service/connection"
    assert loaded_credentials is not None
    assert loaded_credentials.client_id == "client-id"
    assert loaded_credentials.client_secret.get_secret_value() == "client-secret-value"
    assert loaded_token is not None
    assert loaded_token.access_token.get_secret_value() == "access-value"
    assert store.load_credentials("connection") is None
    assert store.load_access_token("connection") is None


def test_keyring_errors_are_sanitized(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_: object) -> None:
        raise KeyringError("backend details")

    monkeypatch.setattr(keychain_module.keyring, "set_password", fail)
    store = KeyringCredentialStore()

    with pytest.raises(TokenStoreError, match="OS Keychain") as caught:
        store.save_credentials(
            "connection",
            ClientCredentials(
                client_id="client-id",
                client_secret=SecretStr("client-secret-value"),
            ),
        )

    assert "backend details" not in str(caught.value)
    assert "client-secret-value" not in str(caught.value)


@pytest.mark.parametrize("priority", [1, 0])
def test_keyring_availability(monkeypatch: pytest.MonkeyPatch, priority: int) -> None:
    class Backend:
        pass

    backend = Backend()
    backend.priority = priority
    monkeypatch.setattr(keychain_module.keyring, "get_keyring", lambda: backend)

    assert KeyringCredentialStore().available() is (priority > 0)


def test_client_credentials_issuer_success_is_sanitized() -> None:
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(dict(request.url.params))
        return httpx.Response(200, json={"access_token": "enterprise-token", "expires_in": 60})

    client = httpx.AsyncClient(
        base_url="https://open.pingcode.com", transport=httpx.MockTransport(handler)
    )
    issuer = PingCodeClientCredentialsIssuer(client=client)
    credentials = ClientCredentials(
        client_id="client-id", client_secret=SecretStr("client-secret-value")
    )

    token = asyncio.run(issuer.issue(credentials))
    asyncio.run(client.aclose())

    assert token.access_token.get_secret_value() == "enterprise-token"
    assert captured == {
        "grant_type": "client_credentials",
        "client_id": "client-id",
        "client_secret": "client-secret-value",
    }


@pytest.mark.parametrize(
    ("response", "invalid_credentials", "match"),
    [
        (httpx.Response(401), True, "HTTP 401"),
        (httpx.Response(503), False, "HTTP 503"),
        (httpx.Response(200, json={"unexpected": "shape"}), False, "invalid response"),
    ],
)
def test_client_credentials_issuer_rejects_errors_without_secret(
    response: httpx.Response, invalid_credentials: bool, match: str
) -> None:
    client = httpx.AsyncClient(
        base_url="https://open.pingcode.com",
        transport=httpx.MockTransport(lambda _: response),
    )
    issuer = PingCodeClientCredentialsIssuer(client=client)
    credentials = ClientCredentials(
        client_id="client-id", client_secret=SecretStr("client-secret-value")
    )

    with pytest.raises(TokenIssueError, match=match) as caught:
        asyncio.run(issuer.issue(credentials))
    asyncio.run(client.aclose())

    assert caught.value.invalid_credentials is invalid_credentials
    assert "client-secret-value" not in str(caught.value)
