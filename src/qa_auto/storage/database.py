from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from qa_auto.cases.models import ExternalCaseMapping, SyncAction, SyncOperationRecord
from qa_auto.defects.models import DefectDraft
from qa_auto.domain.models import AuthMode, ConnectionMetadata, ConnectionState
from qa_auto.domain.runs import ALLOWED_TRANSITIONS, TestRun

SCHEMA = """
CREATE TABLE IF NOT EXISTS connection_metadata (
    connection_id TEXT PRIMARY KEY,
    auth_mode TEXT NOT NULL DEFAULT 'client_credentials',
    principal_type TEXT NOT NULL DEFAULT 'enterprise_application',
    user_id TEXT,
    tenant_id TEXT,
    scopes_json TEXT NOT NULL,
    expires_at TEXT,
    keychain_ref TEXT NOT NULL,
    state TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS idempotency_records (
    key TEXT PRIMARY KEY,
    operation TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    response_ref TEXT,
    status TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trace_id TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    resource TEXT NOT NULL,
    outcome TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS external_case_mappings (
    project_id TEXT NOT NULL,
    library_id TEXT NOT NULL,
    local_case_id TEXT NOT NULL,
    pingcode_case_id TEXT NOT NULL,
    last_synced_local_hash TEXT NOT NULL,
    last_synced_remote_hash TEXT,
    remote_updated_at TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, library_id, local_case_id),
    UNIQUE (project_id, library_id, pingcode_case_id)
);
CREATE TABLE IF NOT EXISTS case_sync_operations (
    preview_id TEXT NOT NULL,
    local_case_id TEXT NOT NULL,
    action TEXT NOT NULL,
    idempotency_key TEXT,
    request_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    remote_case_id TEXT,
    error_code TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (preview_id, local_case_id)
);
CREATE TABLE IF NOT EXISTS test_runs (
    run_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    status TEXT NOT NULL,
    run_json TEXT NOT NULL,
    report_path TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS run_publish_records (
    run_id TEXT NOT NULL,
    destination TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    response_ref TEXT,
    error_code TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, destination),
    FOREIGN KEY (run_id) REFERENCES test_runs(run_id)
);
CREATE TABLE IF NOT EXISTS defect_drafts (
    draft_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    failure_fingerprint TEXT NOT NULL,
    dedup_window TEXT NOT NULL,
    source_run_id TEXT NOT NULL,
    draft_json TEXT NOT NULL,
    status TEXT NOT NULL,
    remote_work_item_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (project_id, failure_fingerprint, dedup_window),
    FOREIGN KEY (source_run_id) REFERENCES test_runs(run_id)
);
"""


class Database:
    def __init__(self, path: Path, *, read_only: bool = False) -> None:
        self.path = path
        self.read_only = read_only

    def _read_only_connection(self) -> sqlite3.Connection:
        if self.path.exists():
            connection = sqlite3.connect(
                f"{self.path.resolve().as_uri()}?mode=ro",
                uri=True,
            )
        else:
            connection = sqlite3.connect(":memory:")
            connection.executescript(SCHEMA)
        connection.execute("PRAGMA query_only = ON")
        return connection

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        if self.read_only:
            connection = self._read_only_connection()
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            yield connection
            if not self.read_only:
                connection.commit()
        finally:
            connection.close()

    def initialize(self) -> None:
        if self.read_only:
            raise ValueError("read-only database handles cannot initialize local state")
        with self.connect() as connection:
            connection.executescript(SCHEMA)
            columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(connection_metadata)").fetchall()
            }
            if "auth_mode" not in columns:
                connection.execute(
                    "ALTER TABLE connection_metadata ADD COLUMN auth_mode TEXT NOT NULL "
                    "DEFAULT 'client_credentials'"
                )
            if "principal_type" not in columns:
                connection.execute(
                    "ALTER TABLE connection_metadata ADD COLUMN principal_type TEXT NOT NULL "
                    "DEFAULT 'enterprise_application'"
                )
            connection.execute(
                "UPDATE connection_metadata SET state = 'renewal_required' "
                "WHERE state = 'refresh_required'"
            )

    def save_connection(self, metadata: ConnectionMetadata) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO connection_metadata (
                    connection_id, auth_mode, principal_type, user_id, tenant_id,
                    scopes_json, expires_at, keychain_ref, state, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(connection_id) DO UPDATE SET
                    auth_mode=excluded.auth_mode,
                    principal_type=excluded.principal_type,
                    user_id=excluded.user_id,
                    tenant_id=excluded.tenant_id,
                    scopes_json=excluded.scopes_json,
                    expires_at=excluded.expires_at,
                    keychain_ref=excluded.keychain_ref,
                    state=excluded.state,
                    updated_at=excluded.updated_at
                """,
                (
                    metadata.connection_id,
                    metadata.auth_mode.value,
                    metadata.principal_type,
                    None,
                    metadata.tenant_id,
                    json.dumps(metadata.scopes),
                    metadata.expires_at.isoformat() if metadata.expires_at else None,
                    metadata.keychain_ref,
                    metadata.state.value,
                    metadata.updated_at.isoformat(),
                ),
            )

    def get_connection(self, connection_id: str) -> ConnectionMetadata | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM connection_metadata WHERE connection_id = ?", (connection_id,)
            ).fetchone()
        if row is None:
            return None
        return ConnectionMetadata(
            connection_id=row["connection_id"],
            auth_mode=AuthMode(row["auth_mode"]),
            principal_type=row["principal_type"],
            tenant_id=row["tenant_id"],
            scopes=json.loads(row["scopes_json"]),
            expires_at=row["expires_at"],
            keychain_ref=row["keychain_ref"],
            state=ConnectionState(row["state"]),
            updated_at=row["updated_at"],
        )

    @staticmethod
    def request_hash(payload: dict[str, Any]) -> str:
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()

    def reserve_idempotency(self, key: str, operation: str, payload: dict[str, Any]) -> bool:
        request_hash = self.request_hash(payload)
        now = datetime.now(UTC).isoformat()
        try:
            with self.connect() as connection:
                connection.execute(
                    """
                    INSERT INTO idempotency_records
                        (key, operation, request_hash, status, updated_at)
                    VALUES (?, ?, ?, 'pending', ?)
                    """,
                    (key, operation, request_hash, now),
                )
            return True
        except sqlite3.IntegrityError:
            with self.connect() as connection:
                row = connection.execute(
                    "SELECT operation, request_hash, status FROM idempotency_records WHERE key = ?",
                    (key,),
                ).fetchone()
            if row and (row["operation"] != operation or row["request_hash"] != request_hash):
                raise ValueError(
                    "idempotency key reused with different operation or payload"
                ) from None
            if row and row["status"] == "failed":
                with self.connect() as connection:
                    connection.execute(
                        """
                        UPDATE idempotency_records
                        SET status = 'pending', response_ref = NULL, updated_at = ?
                        WHERE key = ? AND status = 'failed'
                        """,
                        (now, key),
                    )
                return True
            return False

    def complete_idempotency(self, key: str, response_ref: str) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE idempotency_records
                SET status = 'completed', response_ref = ?, updated_at = ?
                WHERE key = ?
                """,
                (response_ref, datetime.now(UTC).isoformat(), key),
            )

    def fail_idempotency(self, key: str, *, status: str) -> None:
        if status not in {"failed", "uncertain"}:
            raise ValueError("invalid idempotency failure status")
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE idempotency_records
                SET status = ?, updated_at = ?
                WHERE key = ?
                """,
                (status, datetime.now(UTC).isoformat(), key),
            )

    def get_idempotency(self, key: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT key, operation, request_hash, response_ref, status, updated_at
                FROM idempotency_records WHERE key = ?
                """,
                (key,),
            ).fetchone()
        return dict(row) if row else None

    def audit(
        self,
        *,
        trace_id: str,
        actor: str,
        action: str,
        resource: str,
        outcome: str,
    ) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO audit_events
                    (trace_id, actor, action, resource, outcome, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (trace_id, actor, action, resource, outcome, datetime.now(UTC).isoformat()),
            )

    def save_case_mapping(self, mapping: ExternalCaseMapping) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO external_case_mappings (
                    project_id, library_id, local_case_id, pingcode_case_id,
                    last_synced_local_hash, last_synced_remote_hash,
                    remote_updated_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id, library_id, local_case_id) DO UPDATE SET
                    pingcode_case_id=excluded.pingcode_case_id,
                    last_synced_local_hash=excluded.last_synced_local_hash,
                    last_synced_remote_hash=excluded.last_synced_remote_hash,
                    remote_updated_at=excluded.remote_updated_at,
                    updated_at=excluded.updated_at
                """,
                (
                    mapping.project_id,
                    mapping.library_id,
                    mapping.local_case_id,
                    mapping.pingcode_case_id,
                    mapping.last_synced_local_hash,
                    mapping.last_synced_remote_hash,
                    mapping.remote_updated_at,
                    mapping.updated_at.isoformat(),
                ),
            )

    def get_case_mapping(
        self,
        project_id: str,
        library_id: str,
        local_case_id: str,
    ) -> ExternalCaseMapping | None:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM external_case_mappings
                WHERE project_id = ? AND library_id = ? AND local_case_id = ?
                """,
                (project_id, library_id, local_case_id),
            ).fetchone()
        return ExternalCaseMapping.model_validate(dict(row)) if row else None

    def list_case_mappings(
        self,
        project_id: str,
        library_id: str,
    ) -> list[ExternalCaseMapping]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM external_case_mappings
                WHERE project_id = ? AND library_id = ?
                ORDER BY local_case_id
                """,
                (project_id, library_id),
            ).fetchall()
        return [ExternalCaseMapping.model_validate(dict(row)) for row in rows]

    def record_sync_operation(
        self,
        *,
        preview_id: str,
        local_case_id: str,
        action: SyncAction,
        request_payload: dict[str, Any],
        status: str,
        idempotency_key: str | None = None,
        remote_case_id: str | None = None,
        error_code: str | None = None,
    ) -> None:
        if status not in {"pending", "applied", "failed"}:
            raise ValueError("invalid case sync operation status")
        request_hash = self.request_hash(request_payload)
        with self.connect() as connection:
            existing = connection.execute(
                """
                SELECT action, idempotency_key, request_hash
                FROM case_sync_operations
                WHERE preview_id = ? AND local_case_id = ?
                """,
                (preview_id, local_case_id),
            ).fetchone()
            if existing and (
                existing["action"] != action.value
                or existing["idempotency_key"] != idempotency_key
                or existing["request_hash"] != request_hash
            ):
                raise ValueError(
                    "case sync operation cannot change action, idempotency key, or request payload"
                )
            connection.execute(
                """
                INSERT INTO case_sync_operations (
                    preview_id, local_case_id, action, idempotency_key,
                    request_hash, status, remote_case_id, error_code, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(preview_id, local_case_id) DO UPDATE SET
                    action=excluded.action,
                    idempotency_key=excluded.idempotency_key,
                    request_hash=excluded.request_hash,
                    status=excluded.status,
                    remote_case_id=excluded.remote_case_id,
                    error_code=excluded.error_code,
                    updated_at=excluded.updated_at
                """,
                (
                    preview_id,
                    local_case_id,
                    action.value,
                    idempotency_key,
                    request_hash,
                    status,
                    remote_case_id,
                    error_code,
                    datetime.now(UTC).isoformat(),
                ),
            )

    def list_sync_operations(self, preview_id: str) -> list[SyncOperationRecord]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM case_sync_operations
                WHERE preview_id = ? ORDER BY local_case_id
                """,
                (preview_id,),
            ).fetchall()
        return [SyncOperationRecord.model_validate(dict(row)) for row in rows]

    @staticmethod
    def _run_identity(run: TestRun) -> dict[str, Any]:
        return {
            "run_id": run.run_id,
            "project_id": run.project_id,
            "revision": run.revision,
            "environment": run.environment,
            "runner": run.runner.model_dump(mode="json"),
            "trigger": run.trigger.model_dump(mode="json"),
            "correlation": run.correlation.model_dump(mode="json"),
        }

    def record_test_run(self, run: TestRun, *, report_path: str | None = None) -> bool:
        now = datetime.now(UTC).isoformat()
        serialized = run.model_dump_json()
        with self.connect() as connection:
            row = connection.execute(
                "SELECT run_json, report_path FROM test_runs WHERE run_id = ?", (run.run_id,)
            ).fetchone()
            if row is None:
                connection.execute(
                    """
                    INSERT INTO test_runs (
                        run_id, project_id, status, run_json, report_path, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run.run_id,
                        run.project_id,
                        run.status.value,
                        serialized,
                        report_path,
                        now,
                        now,
                    ),
                )
                return True
            existing = TestRun.model_validate_json(row["run_json"])
            if self._run_identity(existing) != self._run_identity(run):
                raise ValueError("run_id cannot be reused for a different immutable run identity")
            if run.status.value == "queued" and existing.status.value not in {
                "queued",
                "running",
            }:
                return False
            if existing == run and (report_path is None or row["report_path"] == report_path):
                return False
            if existing.status != run.status and run.status not in ALLOWED_TRANSITIONS.get(
                existing.status, set()
            ):
                raise ValueError(
                    "stored run cannot transition from "
                    f"{existing.status.value} to {run.status.value}"
                )
            connection.execute(
                """
                UPDATE test_runs
                SET status = ?, run_json = ?, report_path = COALESCE(?, report_path), updated_at = ?
                WHERE run_id = ?
                """,
                (run.status.value, serialized, report_path, now, run.run_id),
            )
        return False

    def get_test_run(self, run_id: str) -> tuple[TestRun, str | None] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT run_json, report_path FROM test_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
        if row is None:
            return None
        return TestRun.model_validate_json(row["run_json"]), row["report_path"]

    def record_run_publish(
        self,
        *,
        run_id: str,
        destination: str,
        request_payload: dict[str, Any],
        status: str,
        response_ref: str | None = None,
        error_code: str | None = None,
    ) -> bool:
        if status not in {"disabled", "mock", "pending", "completed", "failed"}:
            raise ValueError("invalid run publish status")
        request_hash = self.request_hash(request_payload)
        now = datetime.now(UTC).isoformat()
        with self.connect() as connection:
            existing = connection.execute(
                """
                SELECT request_hash, status FROM run_publish_records
                WHERE run_id = ? AND destination = ?
                """,
                (run_id, destination),
            ).fetchone()
            if existing is not None:
                if existing["request_hash"] != request_hash:
                    raise ValueError("run publish destination cannot be reused with a new payload")
                allowed_transitions = {
                    "pending": {"failed", "completed"},
                    "failed": {"pending", "completed"},
                }
                if status != existing["status"]:
                    if status not in allowed_transitions.get(existing["status"], set()):
                        raise ValueError("invalid run publish status transition")
                    connection.execute(
                        """
                        UPDATE run_publish_records
                        SET status = ?, response_ref = ?, error_code = ?, updated_at = ?
                        WHERE run_id = ? AND destination = ?
                        """,
                        (status, response_ref, error_code, now, run_id, destination),
                    )
                return False
            connection.execute(
                """
                INSERT INTO run_publish_records (
                    run_id, destination, request_hash, status,
                    response_ref, error_code, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    destination,
                    request_hash,
                    status,
                    response_ref,
                    error_code,
                    now,
                ),
            )
        return True

    def get_run_publish(self, run_id: str, destination: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT run_id, destination, request_hash, status,
                       response_ref, error_code, updated_at
                FROM run_publish_records WHERE run_id = ? AND destination = ?
                """,
                (run_id, destination),
            ).fetchone()
        return dict(row) if row else None

    def record_defect_draft(
        self,
        draft: DefectDraft,
        *,
        status: str,
        remote_work_item_id: str | None = None,
    ) -> tuple[bool, DefectDraft | None]:
        if status not in {"local_draft", "disabled", "mock", "published", "failed"}:
            raise ValueError("invalid defect draft status")
        now = datetime.now(UTC).isoformat()
        try:
            with self.connect() as connection:
                connection.execute(
                    """
                    INSERT INTO defect_drafts (
                        draft_id, project_id, failure_fingerprint, dedup_window,
                        source_run_id, draft_json, status, remote_work_item_id,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        draft.draft_id,
                        draft.local_project_id,
                        draft.failure.fingerprint,
                        draft.dedup_window,
                        draft.source_run_id,
                        draft.model_dump_json(),
                        status,
                        remote_work_item_id,
                        now,
                        now,
                    ),
                )
            return True, None
        except sqlite3.IntegrityError:
            existing = self.get_defect_draft(
                project_id=draft.local_project_id,
                failure_fingerprint=draft.failure.fingerprint,
                dedup_window=draft.dedup_window,
            )
            if existing is None:
                raise
            return False, existing[0]

    def save_defect_draft(
        self,
        draft: DefectDraft,
        *,
        status: str,
        remote_work_item_id: str | None = None,
    ) -> None:
        if status not in {"local_draft", "published", "failed", "uncertain"}:
            raise ValueError("invalid defect draft status")
        now = datetime.now(UTC).isoformat()
        with self.connect() as connection:
            existing = connection.execute(
                """
                SELECT draft_id FROM defect_drafts
                WHERE project_id = ? AND failure_fingerprint = ? AND dedup_window = ?
                """,
                (draft.local_project_id, draft.failure.fingerprint, draft.dedup_window),
            ).fetchone()
            if existing is not None and existing["draft_id"] != draft.draft_id:
                raise ValueError("defect fingerprint is already bound to a different draft")
            connection.execute(
                """
                INSERT INTO defect_drafts (
                    draft_id, project_id, failure_fingerprint, dedup_window,
                    source_run_id, draft_json, status, remote_work_item_id,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(draft_id) DO UPDATE SET
                    draft_json=excluded.draft_json,
                    status=excluded.status,
                    remote_work_item_id=excluded.remote_work_item_id,
                    updated_at=excluded.updated_at
                """,
                (
                    draft.draft_id,
                    draft.local_project_id,
                    draft.failure.fingerprint,
                    draft.dedup_window,
                    draft.source_run_id,
                    draft.model_dump_json(),
                    status,
                    remote_work_item_id,
                    now,
                    now,
                ),
            )

    def get_defect_draft_record(
        self,
        *,
        project_id: str,
        failure_fingerprint: str,
        dedup_window: str,
    ) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT draft_id, source_run_id, status, remote_work_item_id, updated_at
                FROM defect_drafts
                WHERE project_id = ? AND failure_fingerprint = ? AND dedup_window = ?
                """,
                (project_id, failure_fingerprint, dedup_window),
            ).fetchone()
        return dict(row) if row else None

    def get_defect_draft(
        self,
        *,
        project_id: str,
        failure_fingerprint: str,
        dedup_window: str,
    ) -> tuple[DefectDraft, str] | None:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT draft_json, status FROM defect_drafts
                WHERE project_id = ? AND failure_fingerprint = ? AND dedup_window = ?
                """,
                (project_id, failure_fingerprint, dedup_window),
            ).fetchone()
        if row is None:
            return None
        return DefectDraft.model_validate_json(row["draft_json"]), row["status"]
