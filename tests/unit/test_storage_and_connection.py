import asyncio
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import SecretStr

from qa_auto.auth.client_credentials import TokenIssueError
from qa_auto.auth.connection import ConnectionManager
from qa_auto.auth.keychain import MemoryCredentialStore
from qa_auto.auth.tokens import AccessToken, ClientCredentials
from qa_auto.domain.models import AuthMode, ConnectionState
from qa_auto.storage.database import Database


def manager(tmp_path: Path) -> tuple[ConnectionManager, Database, MemoryCredentialStore]:
    database = Database(tmp_path / "state.db")
    database.initialize()
    store = MemoryCredentialStore()
    return ConnectionManager(database, store), database, store


def credentials() -> ClientCredentials:
    return ClientCredentials(
        client_id="client-id",
        client_secret=SecretStr("client-secret-value"),
    )


def access_token(*, expires_at: datetime | None = None) -> AccessToken:
    return AccessToken(access_token=SecretStr("access-secret"), expires_at=expires_at)


def test_credentials_and_tokens_stay_out_of_sqlite(tmp_path: Path) -> None:
    connection, _, _ = manager(tmp_path)

    metadata = connection.connect(
        "app",
        credentials(),
        access_token(expires_at=datetime.now(UTC) + timedelta(hours=1)),
        tenant_id="tenant-1",
    )

    database_bytes = (tmp_path / "state.db").read_bytes()
    assert b"access-secret" not in database_bytes
    assert b"client-secret-value" not in database_bytes
    assert metadata.keychain_ref == "memory://app"
    assert metadata.auth_mode is AuthMode.CLIENT_CREDENTIALS
    assert connection.status("app").state is ConnectionState.CONNECTED


def test_database_migrates_phase1_authorization_code_metadata(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(
            """
            CREATE TABLE connection_metadata (
                connection_id TEXT PRIMARY KEY,
                user_id TEXT,
                tenant_id TEXT,
                scopes_json TEXT NOT NULL,
                expires_at TEXT,
                keychain_ref TEXT NOT NULL,
                state TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            "INSERT INTO connection_metadata VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "legacy",
                "user",
                "tenant",
                "[]",
                None,
                "keyring://legacy",
                "refresh_required",
                datetime.now(UTC).isoformat(),
            ),
        )
        connection.commit()

    database = Database(path)
    database.initialize()

    with database.connect() as connection:
        columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(connection_metadata)")
        }
        row = connection.execute(
            "SELECT auth_mode, principal_type, state FROM connection_metadata"
        ).fetchone()
    assert {"auth_mode", "principal_type"}.issubset(columns)
    assert row["auth_mode"] == "client_credentials"
    assert row["principal_type"] == "enterprise_application"
    assert row["state"] == "renewal_required"


def test_expired_or_missing_token_requires_renewal(tmp_path: Path) -> None:
    connection, _, store = manager(tmp_path)
    expired = datetime.now(UTC) - timedelta(seconds=1)
    connection.connect("expired", credentials(), access_token(expires_at=expired))
    connection.connect("missing", credentials(), access_token())
    store._tokens.pop("missing")

    assert connection.status("expired").state is ConnectionState.RENEWAL_REQUIRED
    assert connection.status("missing").state is ConnectionState.RENEWAL_REQUIRED
    store._credentials.pop("expired")
    assert connection.status("expired").credentials_required is True


def test_disconnect_removes_keychain_credentials_and_token(tmp_path: Path) -> None:
    connection, _, store = manager(tmp_path)
    connection.connect("app", credentials(), access_token())

    connection.disconnect("app")

    assert connection.access_token("app") is None
    assert store.load_credentials("app") is None
    assert connection.status("app").state is ConnectionState.REVOKED
    assert connection.status("app").credentials_required is True


def test_idempotency_reservation_and_conflict(tmp_path: Path) -> None:
    _, database, _ = manager(tmp_path)
    payload = {"case_id": "local-1", "hash": "abc"}

    assert database.reserve_idempotency("key-1", "create_case", payload) is True
    assert database.reserve_idempotency("key-1", "create_case", payload) is False
    database.complete_idempotency("key-1", "remote-1")

    with pytest.raises(ValueError, match="different"):
        database.reserve_idempotency("key-1", "create_case", {"case_id": "other"})


def test_audit_records_only_supplied_metadata(tmp_path: Path) -> None:
    _, database, _ = manager(tmp_path)
    database.audit(
        trace_id="trace-1",
        actor="enterprise-application",
        action="preview",
        resource="project-1",
        outcome="ok",
    )

    with database.connect() as connection:
        row = connection.execute("SELECT * FROM audit_events").fetchone()

    assert row["trace_id"] == "trace-1"
    assert row["actor"] == "enterprise-application"
    assert row["outcome"] == "ok"


def test_connection_renewal_updates_keychain_and_state(tmp_path: Path) -> None:
    connection, _, _ = manager(tmp_path)
    expired = datetime.now(UTC) - timedelta(seconds=1)
    connection.connect("app", credentials(), access_token(expires_at=expired))

    class Issuer:
        async def issue(self, supplied: ClientCredentials) -> AccessToken:
            assert supplied.client_id == "client-id"
            assert supplied.client_secret.get_secret_value() == "client-secret-value"
            return AccessToken(
                access_token=SecretStr("new-access"),
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )

    asyncio.run(connection.renew("app", Issuer()))

    assert connection.access_token("app") == "new-access"
    assert connection.status("app").state is ConnectionState.CONNECTED


@pytest.mark.parametrize(
    ("invalid_credentials", "expected_state"),
    [
        (True, ConnectionState.CREDENTIALS_REQUIRED),
        (False, ConnectionState.RENEWAL_REQUIRED),
    ],
)
def test_connection_renewal_failure_preserves_safe_state(
    tmp_path: Path, invalid_credentials: bool, expected_state: ConnectionState
) -> None:
    connection, _, _ = manager(tmp_path)
    connection.connect("app", credentials(), access_token())

    class FailingIssuer:
        async def issue(self, supplied: ClientCredentials) -> AccessToken:
            del supplied
            raise TokenIssueError(
                "token issuance rejected", invalid_credentials=invalid_credentials
            )

    with pytest.raises(TokenIssueError, match="rejected"):
        asyncio.run(connection.renew("app", FailingIssuer()))

    assert connection.status("app").state is expected_state
