from __future__ import annotations

from datetime import UTC, datetime, timedelta

from pydantic import BaseModel, ConfigDict, Field, SecretStr


class ClientCredentials(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_id: str = Field(min_length=1, max_length=512)
    client_secret: SecretStr


class AccessToken(BaseModel):
    model_config = ConfigDict(extra="forbid")

    access_token: SecretStr
    token_type: str = "Bearer"  # noqa: S105 - OAuth token type, not a credential
    expires_at: datetime | None = None

    @classmethod
    def from_client_credentials_response(cls, payload: dict[str, object]) -> AccessToken:
        expires_in = payload.get("expires_in")
        if not isinstance(expires_in, int | float) or expires_in <= 0:
            raise ValueError("expires_in must be a positive number")
        expires_at = datetime.now(UTC) + timedelta(seconds=float(expires_in))
        return cls(
            access_token=SecretStr(str(payload["access_token"])),
            token_type=str(payload.get("token_type", "Bearer")),
            expires_at=expires_at,
        )
