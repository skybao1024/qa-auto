from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

from qa_auto.config_v2 import get_config_result, read_yaml_config, validate_config_data
from qa_auto.runtime import RuntimeContext, resolve_runtime_context

CONFIG_PATH = "qa-auto.yaml"


class ConfigUpdateError(ValueError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        recovery: str,
        issues: tuple[dict[str, object], ...] = (),
    ) -> None:
        super().__init__(f"{code}: {message} Recovery: {recovery}")
        self.code = code
        self.message = message
        self.recovery = recovery
        self.issues = issues


@dataclass(frozen=True)
class _ConfigPlan:
    context: RuntimeContext
    config_path: Path
    candidate_path: Path
    candidate: dict[str, Any]
    current_fingerprint: str
    preview: dict[str, object]


def _canonical_hash(value: object) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _file_fingerprint(path: Path) -> str:
    try:
        metadata = path.lstat()
        if path.is_symlink() or not path.is_file():
            raise OSError("not a regular file")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        raise ConfigUpdateError(
            "VALIDATION_FAILED",
            "the configuration file is not a safe workspace-owned regular file",
            recovery="replace symbolic links or special files with a regular UTF-8 YAML file",
        ) from exc
    return (
        f"file:{metadata.st_dev}:{metadata.st_ino}:{metadata.st_mode}:"
        f"{metadata.st_size}:{metadata.st_mtime_ns}:{digest}"
    )


def _candidate_file(context: RuntimeContext, value: str | Path) -> Path:
    raw = Path(value).expanduser()
    if ".." in raw.parts:
        raise ConfigUpdateError(
            "VALIDATION_FAILED",
            "candidate config paths cannot contain traversal segments",
            recovery="select a regular candidate YAML file inside workspace_root",
        )
    unresolved = raw if raw.is_absolute() else context.workspace_root / raw
    if unresolved.is_symlink():
        raise ConfigUpdateError(
            "VALIDATION_FAILED",
            "the candidate config cannot be a symbolic link",
            recovery="use a workspace-owned regular candidate YAML file",
        )
    try:
        candidate = unresolved.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ConfigUpdateError(
            "VALIDATION_FAILED",
            "the candidate config does not resolve to an existing file",
            recovery="create a regular candidate YAML file inside workspace_root",
        ) from exc
    if not candidate.is_relative_to(context.workspace_root) or not candidate.is_file():
        raise ConfigUpdateError(
            "VALIDATION_FAILED",
            "the candidate config must be a file contained by workspace_root",
            recovery="select a regular candidate YAML file inside workspace_root",
        )
    return candidate


def _validated_config(
    context: RuntimeContext,
    value: object,
    *,
    role: Literal["current", "candidate"],
) -> dict[str, Any]:
    result = validate_config_data(context, value)
    normalized = result["normalized"]
    if result["valid"] is not True or not isinstance(normalized, dict):
        raw_issues = result["issues"]
        issues = tuple(raw_issues) if isinstance(raw_issues, list) else ()
        raise ConfigUpdateError(
            "VALIDATION_FAILED",
            f"the {role} config does not satisfy the v2 contract",
            recovery=(
                "resolve every reported issue in the candidate and generate a new preview"
                if role == "candidate"
                else "repair qa-auto.yaml before attempting a config update"
            ),
            issues=issues,
        )
    return normalized


def _pointer(parts: tuple[str, ...]) -> str:
    if not parts:
        return "/"
    return "/" + "/".join(part.replace("~", "~0").replace("/", "~1") for part in parts)


def _changes(
    current: object,
    candidate: object,
    path: tuple[str, ...] = (),
) -> list[dict[str, object]]:
    if isinstance(current, Mapping) and isinstance(candidate, Mapping):
        changes: list[dict[str, object]] = []
        for key in sorted(set(current) | set(candidate), key=str):
            child_path = (*path, str(key))
            if key not in current:
                changes.append(
                    {"operation": "add", "path": _pointer(child_path), "after": candidate[key]}
                )
            elif key not in candidate:
                changes.append(
                    {"operation": "remove", "path": _pointer(child_path), "before": current[key]}
                )
            else:
                changes.extend(_changes(current[key], candidate[key], child_path))
        return changes
    if current == candidate:
        return []
    return [
        {
            "operation": "replace",
            "path": _pointer(path),
            "before": current,
            "after": candidate,
        }
    ]


def _config_plan(
    workspace_root: str | Path,
    candidate_path: str | Path,
    *,
    plugin_root: str | Path | None,
) -> _ConfigPlan:
    context = resolve_runtime_context(workspace_root, plugin_root=plugin_root)
    config_path = context.workspace_root / CONFIG_PATH
    current_result = get_config_result(context)
    current = current_result["config"]
    if not isinstance(current, dict):
        raw_issues = current_result["diagnostics"]
        issues = tuple(raw_issues) if isinstance(raw_issues, list) else ()
        raise ConfigUpdateError(
            "VALIDATION_FAILED",
            "the current config does not satisfy the v2 contract",
            recovery="repair qa-auto.yaml before attempting a config update",
            issues=issues,
        )
    current = _validated_config(context, current, role="current")
    candidate_file = _candidate_file(context, candidate_path)
    candidate = _validated_config(
        context,
        read_yaml_config(candidate_file),
        role="candidate",
    )
    current_fingerprint = _file_fingerprint(config_path)
    candidate_fingerprint = _file_fingerprint(candidate_file)
    changes = _changes(current, candidate)
    relative_candidate = candidate_file.relative_to(context.workspace_root).as_posix()
    scope_payload = {
        "operation": "config_update_v2",
        "workspace_root": str(context.workspace_root),
        "config_path": CONFIG_PATH,
        "candidate_path": relative_candidate,
        "current_fingerprint": current_fingerprint,
        "candidate_fingerprint": candidate_fingerprint,
        "current_digest": _canonical_hash(current),
        "candidate_digest": _canonical_hash(candidate),
    }
    digest = _canonical_hash(scope_payload)
    preview: dict[str, object] = {
        "preview_id": f"config-update-{digest}",
        "scope_digest": f"sha256:{digest}",
        "config_path": CONFIG_PATH,
        "candidate_path": relative_candidate,
        "current_digest": f"sha256:{scope_payload['current_digest']}",
        "candidate_digest": f"sha256:{scope_payload['candidate_digest']}",
        "changes": changes,
        "changed_paths": [str(item["path"]) for item in changes],
        "unchanged": not changes,
    }
    return _ConfigPlan(
        context=context,
        config_path=config_path,
        candidate_path=candidate_file,
        candidate=candidate,
        current_fingerprint=current_fingerprint,
        preview=preview,
    )


def preview_config_update(
    workspace_root: str | Path,
    candidate_path: str | Path,
    *,
    plugin_root: str | Path | None = None,
) -> dict[str, object]:
    return _config_plan(
        workspace_root,
        candidate_path,
        plugin_root=plugin_root,
    ).preview


def _config_bytes(config: dict[str, Any]) -> bytes:
    return yaml.safe_dump(
        config,
        allow_unicode=True,
        sort_keys=False,
    ).encode("utf-8")


def _replace_config(plan: _ConfigPlan) -> None:
    workspace = plan.context.workspace_root
    try:
        mode = stat.S_IMODE(plan.config_path.lstat().st_mode) & 0o777
        descriptor, temp_name = tempfile.mkstemp(prefix=".qa-auto-config-", dir=workspace)
    except OSError as exc:
        raise ConfigUpdateError(
            "LOCAL_WRITE_FAILED",
            "the workspace config staging file could not be created",
            recovery="inspect workspace permissions and generate a fresh preview",
        ) from exc
    temp_path = Path(temp_name)
    try:
        os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "wb") as stream:
            descriptor = -1
            stream.write(_config_bytes(plan.candidate))
            stream.flush()
            os.fsync(stream.fileno())
        if _file_fingerprint(plan.config_path) != plan.current_fingerprint:
            raise ConfigUpdateError(
                "SCOPE_MISMATCH",
                "qa-auto.yaml changed while the confirmed update was being staged",
                recovery="discard the stale scope and generate a new config preview",
            )
        os.replace(temp_path, plan.config_path)
        directory_descriptor = os.open(workspace, os.O_RDONLY)
        try:
            os.fsync(directory_descriptor)
        finally:
            os.close(directory_descriptor)
    except ConfigUpdateError:
        raise
    except OSError as exc:
        raise ConfigUpdateError(
            "LOCAL_WRITE_FAILED",
            "the confirmed config update could not be committed atomically",
            recovery="inspect workspace permissions and generate a fresh preview",
        ) from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        temp_path.unlink(missing_ok=True)


def apply_config_update(
    workspace_root: str | Path,
    candidate_path: str | Path,
    *,
    preview_id: str,
    scope_digest: str,
    confirmed: bool,
    plugin_root: str | Path | None = None,
) -> dict[str, object]:
    if not confirmed:
        raise ConfigUpdateError(
            "AUTHORIZATION_REQUIRED",
            "config update requires explicit confirmation",
            recovery="review the exact diff and retry with confirmed=true",
        )
    plan = _config_plan(
        workspace_root,
        candidate_path,
        plugin_root=plugin_root,
    )
    if preview_id != plan.preview["preview_id"] or scope_digest != plan.preview["scope_digest"]:
        raise ConfigUpdateError(
            "SCOPE_MISMATCH",
            "the config update scope changed after preview",
            recovery="generate a new preview and confirm its exact scope",
        )
    changed_paths = plan.preview["changed_paths"]
    if not isinstance(changed_paths, list):
        raise ConfigUpdateError(
            "LOCAL_WRITE_FAILED",
            "the config update plan is internally inconsistent",
            recovery="reinstall or restore a verified QA Auto plugin package",
        )
    if changed_paths:
        _replace_config(plan)
        final_result = get_config_result(plan.context)
        final_config = final_result["config"]
        if not isinstance(final_config, dict) or _canonical_hash(final_config) != _canonical_hash(
            plan.candidate
        ):
            raise ConfigUpdateError(
                "LOCAL_WRITE_FAILED",
                "the committed config does not match the confirmed candidate",
                recovery="inspect qa-auto.yaml and generate a fresh preview",
            )
    return {
        "operation_id": f"config-update-{scope_digest.removeprefix('sha256:')}",
        "scope_digest": scope_digest,
        "config_path": CONFIG_PATH,
        "updated": bool(changed_paths),
        "changed_paths": changed_paths,
        "config_digest": plan.preview["candidate_digest"],
    }
