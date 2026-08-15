from __future__ import annotations

import os
from pathlib import Path

from qa_auto.auth.connection import ConnectionManager
from qa_auto.auth.keychain import KeyringCredentialStore
from qa_auto.storage.database import Database

DEFAULT_CONNECTION_ID = "default"


def project_root() -> Path:
    configured = os.environ.get("QA_AUTO_PROJECT_ROOT")
    return Path(configured).expanduser().resolve() if configured else Path.cwd().resolve()


def state_dir(root: Path | None = None) -> Path:
    configured = os.environ.get("QA_AUTO_STATE_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    return (root or project_root()) / ".qa-auto"


def connection_manager(root: Path | None = None) -> ConnectionManager:
    return ConnectionManager(state_database(root), KeyringCredentialStore())


def state_database(root: Path | None = None) -> Database:
    database = Database(state_dir(root) / "state.db")
    database.initialize()
    return database
