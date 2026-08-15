from __future__ import annotations

import httpx

from qa_auto.auth.tokens import AccessToken, ClientCredentials


class TokenIssueError(RuntimeError):
    def __init__(self, message: str, *, invalid_credentials: bool = False) -> None:
        super().__init__(message)
        self.invalid_credentials = invalid_credentials


class PingCodeClientCredentialsIssuer:
    """Issue a PingCode enterprise token without logging credential-bearing query data."""

    def __init__(
        self,
        *,
        base_url: str = "https://open.pingcode.com",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._owns_client = client is None
        self.client = client or httpx.AsyncClient(base_url=base_url, timeout=20.0)

    async def issue(self, credentials: ClientCredentials) -> AccessToken:
        try:
            response = await self.client.get(
                "/v1/auth/token",
                params={
                    "grant_type": "client_credentials",
                    "client_id": credentials.client_id,
                    "client_secret": credentials.client_secret.get_secret_value(),
                },
            )
        except httpx.TransportError as exc:
            raise TokenIssueError("PingCode enterprise token request transport failed") from exc
        if not response.is_success:
            raise TokenIssueError(
                f"PingCode enterprise token request failed with HTTP {response.status_code}",
                invalid_credentials=response.status_code in {400, 401, 403},
            )
        try:
            payload = response.json()
            if not isinstance(payload, dict):
                raise TypeError
            return AccessToken.from_client_credentials_response(payload)
        except (KeyError, TypeError, ValueError) as exc:
            raise TokenIssueError(
                "PingCode enterprise token request returned an invalid response"
            ) from exc

    async def close(self) -> None:
        if self._owns_client:
            await self.client.aclose()
