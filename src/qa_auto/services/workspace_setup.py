from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

from qa_auto.config_v2 import read_yaml_config, validate_config_data
from qa_auto.runtime import RuntimeContext, resolve_runtime_context
from qa_auto.storage.database import Database

InitTemplate = Literal["minimal"]
DIRECTORY_ASSETS = (
    "qa-tests",
    "qa-tests/sources",
    "qa-tests/cases",
    "qa-tests/automation",
    "qa-tests/runs",
    "qa-tests/handoffs",
    ".qa-auto",
)
CONFIG_PATH = "qa-auto.yaml"
STATE_DB_PATH = ".qa-auto/state.db"
ASSET_ORDER = (*DIRECTORY_ASSETS, CONFIG_PATH, STATE_DB_PATH)
REQUIRED_STATE_TABLES = {"connection_metadata", "idempotency_records", "audit_events"}


class WorkspaceSetupError(ValueError):
    def __init__(self, code: str, message: str, *, recovery: str) -> None:
        super().__init__(f"{code}: {message} Recovery: {recovery}")
        self.code = code
        self.message = message
        self.recovery = recovery


@dataclass(frozen=True)
class _AssetObservation:
    path: str
    state: Literal["create", "conflict", "unchanged"]
    scope_fingerprint: str


def _canonical_hash(value: object) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _template_config(context: RuntimeContext, template: InitTemplate) -> dict[str, Any]:
    if template != "minimal":
        raise WorkspaceSetupError(
            "VALIDATION_FAILED",
            "only the frozen minimal initialization template is supported",
            recovery="use template='minimal'",
        )
    path = (
        context.plugin_root
        / "contracts"
        / "qa-auto-v2"
        / "examples"
        / "valid"
        / "config-minimal.json"
    )
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WorkspaceSetupError(
            "RUNTIME_METADATA_INVALID",
            "the packaged minimal config template cannot be loaded",
            recovery="reinstall or restore a verified QA Auto plugin package",
        ) from exc
    if not isinstance(value, dict):
        raise WorkspaceSetupError(
            "RUNTIME_METADATA_INVALID",
            "the packaged minimal config template is invalid",
            recovery="reinstall or restore a verified QA Auto plugin package",
        )
    value["pingcode"]["project_id"] = "configure-project-id"
    value["secrets"]["pingcode_credential_alias"] = "configure-credential-alias"
    validation = validate_config_data(context, value)
    if not validation["valid"] or not isinstance(validation["normalized"], dict):
        raise WorkspaceSetupError(
            "RUNTIME_METADATA_INVALID",
            "the packaged minimal config template does not satisfy config v2",
            recovery="reinstall or restore a verified QA Auto plugin package",
        )
    return validation["normalized"]


def _config_bytes(config: dict[str, Any]) -> bytes:
    return yaml.safe_dump(
        config,
        allow_unicode=True,
        sort_keys=False,
    ).encode("utf-8")


def _lexists(path: Path) -> bool:
    return os.path.lexists(path)


def _file_fingerprint(path: Path) -> str:
    try:
        stat = path.lstat()
        if path.is_symlink():
            return f"symlink:{stat.st_mode}:{stat.st_size}"
        if path.is_file():
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                digest.update(stream.read(1_048_576))
            return f"file:{stat.st_size}:{stat.st_mtime_ns}:{digest.hexdigest()}"
        return f"other:{stat.st_mode}:{stat.st_size}"
    except OSError:
        return "unreadable"


def _recognized_state_database(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    try:
        uri = f"{path.resolve(strict=True).as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            tables = {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
    except (OSError, RuntimeError, sqlite3.DatabaseError):
        return False
    return REQUIRED_STATE_TABLES.issubset(tables)


def _observe_directory(context: RuntimeContext, relative_path: str) -> _AssetObservation:
    path = context.workspace_root / relative_path
    if not _lexists(path):
        return _AssetObservation(relative_path, "create", "directory")
    if path.is_symlink() or not path.is_dir():
        return _AssetObservation(relative_path, "conflict", _file_fingerprint(path))
    return _AssetObservation(relative_path, "unchanged", "directory")


def _observe_config(
    context: RuntimeContext,
    target_config: dict[str, Any],
) -> _AssetObservation:
    path = context.workspace_root / CONFIG_PATH
    target_fingerprint = f"config-v2:{_canonical_hash(target_config)}"
    if not _lexists(path):
        return _AssetObservation(CONFIG_PATH, "create", target_fingerprint)
    if path.is_symlink() or not path.is_file():
        return _AssetObservation(CONFIG_PATH, "conflict", _file_fingerprint(path))
    try:
        value = read_yaml_config(path)
        validation = validate_config_data(context, value)
    except ValueError:
        return _AssetObservation(CONFIG_PATH, "conflict", _file_fingerprint(path))
    normalized = validation["normalized"]
    if not validation["valid"] or not isinstance(normalized, dict):
        return _AssetObservation(CONFIG_PATH, "conflict", _file_fingerprint(path))
    return _AssetObservation(
        CONFIG_PATH,
        "unchanged",
        f"config-v2:{_canonical_hash(normalized)}",
    )


def _observe_state_database(context: RuntimeContext) -> _AssetObservation:
    path = context.workspace_root / STATE_DB_PATH
    if not _lexists(path):
        return _AssetObservation(STATE_DB_PATH, "create", "qa-auto-state-db:v1")
    if _recognized_state_database(path):
        return _AssetObservation(STATE_DB_PATH, "unchanged", "qa-auto-state-db:v1")
    return _AssetObservation(STATE_DB_PATH, "conflict", _file_fingerprint(path))


def _observations(
    context: RuntimeContext,
    target_config: dict[str, Any],
) -> tuple[_AssetObservation, ...]:
    directories = tuple(_observe_directory(context, path) for path in DIRECTORY_ASSETS)
    return (*directories, _observe_config(context, target_config), _observe_state_database(context))


def preview_workspace_init(
    workspace_root: str | Path,
    *,
    template: InitTemplate = "minimal",
    plugin_root: str | Path | None = None,
) -> dict[str, object]:
    context = resolve_runtime_context(workspace_root, plugin_root=plugin_root)
    target_config = _template_config(context, template)
    observed = _observations(context, target_config)
    scope_payload = {
        "operation": "workspace_init_v2",
        "workspace_root": str(context.workspace_root),
        "state_root": str(context.state_root),
        "template": template,
        "assets": [
            {"path": item.path, "fingerprint": item.scope_fingerprint}
            for item in observed
        ],
    }
    digest = _canonical_hash(scope_payload)
    return {
        "preview_id": f"workspace-init-{digest}",
        "scope_digest": f"sha256:{digest}",
        "creates": [item.path for item in observed if item.state == "create"],
        "conflicts": [item.path for item in observed if item.state == "conflict"],
        "unchanged": [item.path for item in observed if item.state == "unchanged"],
    }


def _create_directory(context: RuntimeContext, path: Path) -> bool:
    _verify_parent_boundary(context, path)
    try:
        path.mkdir()
        return True
    except FileExistsError:
        if path.is_symlink() or not path.is_dir():
            raise
        return False


def _verify_parent_boundary(context: RuntimeContext, path: Path) -> None:
    try:
        parent = path.parent.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise WorkspaceSetupError(
            "LOCAL_WRITE_FAILED",
            "an initialization asset parent cannot be resolved safely",
            recovery="remove symbolic links and retry with a fresh preview",
        ) from exc
    if parent != context.workspace_root and not parent.is_relative_to(context.workspace_root):
        raise WorkspaceSetupError(
            "LOCAL_WRITE_FAILED",
            "an initialization asset parent escaped workspace_root",
            recovery="remove symbolic links and retry with a fresh preview",
        )


def _create_config(
    path: Path,
    content: bytes,
    context: RuntimeContext,
    target_config: dict[str, Any],
) -> bool:
    _verify_parent_boundary(context, path)
    try:
        with path.open("xb") as stream:
            stream.write(content)
        return True
    except FileExistsError:
        observation = _observe_config(context, target_config)
        if observation.state == "unchanged" and observation.scope_fingerprint == (
            f"config-v2:{_canonical_hash(target_config)}"
        ):
            return False
        raise


def _create_state_database(context: RuntimeContext, path: Path) -> bool:
    _verify_parent_boundary(context, path)
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        if _recognized_state_database(path):
            return False
        raise
    else:
        os.close(descriptor)
    try:
        Database(path).initialize()
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return True


def apply_workspace_init(
    workspace_root: str | Path,
    *,
    preview_id: str,
    scope_digest: str,
    confirmed: bool,
    template: InitTemplate = "minimal",
    plugin_root: str | Path | None = None,
) -> dict[str, object]:
    if not confirmed:
        raise WorkspaceSetupError(
            "AUTHORIZATION_REQUIRED",
            "workspace initialization requires explicit confirmation",
            recovery="review the preview and retry with confirmed=true",
        )
    current = preview_workspace_init(
        workspace_root,
        template=template,
        plugin_root=plugin_root,
    )
    if preview_id != current["preview_id"] or scope_digest != current["scope_digest"]:
        raise WorkspaceSetupError(
            "SCOPE_MISMATCH",
            "the workspace initialization scope changed after preview",
            recovery="generate a new preview and confirm its exact scope",
        )
    if current["conflicts"]:
        raise WorkspaceSetupError(
            "WORKSPACE_CONFLICT",
            "workspace assets conflict with the v2 initialization contract",
            recovery="resolve the reported conflicts without deleting unrelated user data",
        )

    context = resolve_runtime_context(workspace_root, plugin_root=plugin_root)
    target_config = _template_config(context, template)
    content = _config_bytes(target_config)
    created: list[str] = []
    try:
        for relative_path in DIRECTORY_ASSETS:
            if _create_directory(context, context.workspace_root / relative_path):
                created.append(relative_path)
        if _create_config(
            context.workspace_root / CONFIG_PATH,
            content,
            context,
            target_config,
        ):
            created.append(CONFIG_PATH)
        if _create_state_database(context, context.workspace_root / STATE_DB_PATH):
            created.append(STATE_DB_PATH)
    except (OSError, ValueError, sqlite3.DatabaseError) as exc:
        raise WorkspaceSetupError(
            "LOCAL_WRITE_FAILED",
            "workspace initialization could not complete its bounded local writes",
            recovery="inspect filesystem permissions and rerun a fresh preview",
        ) from exc

    final = preview_workspace_init(
        workspace_root,
        template=template,
        plugin_root=plugin_root,
    )
    if final["conflicts"] or final["scope_digest"] != scope_digest:
        raise WorkspaceSetupError(
            "LOCAL_WRITE_FAILED",
            "workspace assets changed while initialization was being applied",
            recovery="inspect the workspace and generate a fresh preview",
        )
    created_set = set(created)
    return {
        "operation_id": f"workspace-init-{scope_digest.removeprefix('sha256:')}",
        "scope_digest": scope_digest,
        "created": [path for path in ASSET_ORDER if path in created_set],
        "unchanged": [path for path in ASSET_ORDER if path not in created_set],
    }
