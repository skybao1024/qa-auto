from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import tomllib
import zipfile
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any

PACKAGE_CHECKSUMS = "PACKAGE-CHECKSUMS.json"
REQUIRED_FILES = (
    Path(".codex-plugin/plugin.json"),
    Path(".mcp.json"),
    Path("README.md"),
    Path("docs/phase-5/README.md"),
    Path("pyproject.toml"),
    Path("runtime-requirements.txt"),
    Path("uv.lock"),
)
PACKAGE_TREES = (Path("skills"), Path("src/qa_auto"), Path("contracts/qa-auto-v2"))
DENIED_NAMES = {
    ".coverage",
    ".env",
    "cookies.txt",
    "credentials.json",
    "state.db",
}
DENIED_SUFFIXES = {".key", ".p12", ".pem", ".pyc"}
SECRET_PATTERNS = {
    "private_key": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    "authorization_header": re.compile(
        r"(?im)^\s*(?:authorization|cookie|set-cookie)\s*:\s*"
        r"(?!\[REDACTED\]|<[^>]+>)[^\s]{8,}"
    ),
    "bearer_credential": re.compile(
        r"(?i)\bbearer\s+(?!\[REDACTED\]|<[^>]+>)[A-Za-z0-9._~+/=-]{12,}"
    ),
    "assigned_credential": re.compile(
        r"(?i)\b(?:access[_-]?token|refresh[_-]?token|client[_-]?secret|"
        r"api[_-]?key|password)\s*[:=]\s*[\"']"
        r"(?!\[REDACTED\]|<[^>]+>|\$\{)[^\"'\r\n]{8,}[\"']"
    ),
}


@dataclass(frozen=True)
class PackageFile:
    path: str
    sha256: str
    size: int


@dataclass(frozen=True)
class PackageReport:
    ok: bool
    plugin_name: str | None
    plugin_version: str | None
    package_digest: str | None
    files: tuple[PackageFile, ...]
    findings: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "plugin_name": self.plugin_name,
            "plugin_version": self.plugin_version,
            "package_digest": self.package_digest,
            "file_count": len(self.files),
            "files": [asdict(item) for item in self.files],
            "findings": list(self.findings),
            "pingcode_network_requests": 0,
            "pingcode_writes": 0,
        }


def _load_json(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return payload


def _source_files(root: Path) -> tuple[list[Path], list[str]]:
    files: list[Path] = []
    findings: list[str] = []
    for relative in REQUIRED_FILES:
        candidate = root / relative
        if not candidate.is_file():
            findings.append(f"missing required package file: {relative.as_posix()}")
        else:
            files.append(candidate)
    for relative in PACKAGE_TREES:
        directory = root / relative
        if not directory.is_dir():
            findings.append(f"missing required package directory: {relative.as_posix()}")
            continue
        for path in directory.rglob("*"):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            if relative == Path("src/qa_auto") and path.suffix != ".py" and path.name != "py.typed":
                continue
            files.append(path)
    return sorted(set(files), key=lambda path: path.relative_to(root).as_posix()), findings


def _safe_package_file(root: Path, path: Path) -> str | None:
    relative = path.relative_to(root)
    if path.is_symlink():
        return f"symbolic links are not distributable: {relative.as_posix()}"
    if any(part == "__pycache__" for part in relative.parts):
        return f"Python cache file is not distributable: {relative.as_posix()}"
    if path.name in DENIED_NAMES or path.name.startswith(".env."):
        return f"sensitive runtime file is not distributable: {relative.as_posix()}"
    if path.suffix.casefold() in DENIED_SUFFIXES:
        return f"sensitive or generated file is not distributable: {relative.as_posix()}"
    if not path.resolve().is_relative_to(root):
        return f"package file escapes the plugin root: {relative.as_posix()}"
    return None


def _content_findings(root: Path, path: Path) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return [f"unexpected binary package file: {path.relative_to(root).as_posix()}"]
    relative = path.relative_to(root).as_posix()
    return [
        f"possible {name} in package file: {relative}"
        for name, pattern in SECRET_PATTERNS.items()
        if pattern.search(text)
    ]


def _file_record(root: Path, path: Path) -> PackageFile:
    content = path.read_bytes()
    return PackageFile(
        path=path.relative_to(root).as_posix(),
        sha256=hashlib.sha256(content).hexdigest(),
        size=len(content),
    )


def _package_digest(files: list[PackageFile]) -> str:
    digest = hashlib.sha256()
    for item in files:
        digest.update(item.path.encode())
        digest.update(b"\0")
        digest.update(item.sha256.encode())
        digest.update(b"\0")
        digest.update(str(item.size).encode())
        digest.update(b"\n")
    return digest.hexdigest()


def _metadata_findings(root: Path) -> tuple[str | None, str | None, list[str]]:
    findings: list[str] = []
    name: str | None = None
    version: str | None = None
    try:
        manifest = _load_json(root / ".codex-plugin/plugin.json")
        mcp = _load_json(root / ".mcp.json")
        project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError, tomllib.TOMLDecodeError) as exc:
        return None, None, [f"package metadata is invalid: {type(exc).__name__}"]

    manifest_name = manifest.get("name")
    manifest_version = manifest.get("version")
    if isinstance(manifest_name, str):
        name = manifest_name
    else:
        findings.append("plugin manifest name is missing")
    if isinstance(manifest_version, str):
        version = manifest_version
    else:
        findings.append("plugin manifest version is missing")
    if manifest.get("mcpServers") != "./.mcp.json":
        findings.append("plugin manifest MCP path must be ./.mcp.json at the plugin root")

    project_data = project.get("project")
    if not isinstance(project_data, dict):
        findings.append("pyproject project metadata is missing")
    else:
        python_version = project_data.get("requires-python")
        if not isinstance(python_version, str) or ">=3.12" not in python_version:
            findings.append("Python compatibility must retain the >=3.12 floor")
        python_package_version = project_data.get("version")
        manifest_base = version.split("+", 1)[0] if version else None
        if python_package_version != manifest_base:
            findings.append("plugin and Python package base versions do not match")
        scripts = project_data.get("scripts")
        if not isinstance(scripts, dict) or scripts.get("qa-auto-mcp") != "qa_auto.mcp.server:main":
            findings.append("qa-auto-mcp entry point is missing")

    servers = mcp.get("mcpServers")
    server = servers.get("qa-auto") if isinstance(servers, dict) else None
    if not isinstance(server, dict):
        findings.append("bundled qa-auto MCP server configuration is missing")
    else:
        if server.get("command") != "qa-auto-mcp":
            findings.append("bundled MCP server must use the prepared QA Auto runtime")
        args = server.get("args")
        expected_args: list[str] = []
        if args != expected_args:
            findings.append(
                "bundled MCP server must not resolve dependencies inside a Codex task"
            )
        expected_environment = {
            "PLAYWRIGHT_BROWSERS_PATH": "0",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        if server.get("env") != expected_environment:
            findings.append(
                "bundled MCP server must pass only its non-secret runtime roots and controls"
            )
        if any(key in server for key in ("headers", "token", "http_headers")):
            findings.append("bundled MCP configuration must not embed credentials or headers")
    return name, version, findings


def inspect_plugin(plugin_root: Path) -> PackageReport:
    root = plugin_root.expanduser().resolve()
    if not root.is_dir():
        return PackageReport(False, None, None, None, (), ("plugin root is not a directory",))
    source_files, findings = _source_files(root)
    name, version, metadata_findings = _metadata_findings(root)
    findings.extend(metadata_findings)
    records: list[PackageFile] = []
    for path in source_files:
        unsafe = _safe_package_file(root, path)
        if unsafe is not None:
            findings.append(unsafe)
            continue
        findings.extend(_content_findings(root, path))
        records.append(_file_record(root, path))
    package_digest = _package_digest(records) if records else None
    return PackageReport(
        ok=not findings,
        plugin_name=name,
        plugin_version=version,
        package_digest=package_digest,
        files=tuple(records),
        findings=tuple(sorted(set(findings))),
    )


def _checksum_payload(report: PackageReport) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "plugin_name": report.plugin_name,
        "plugin_version": report.plugin_version,
        "package_digest": report.package_digest,
        "files": [asdict(item) for item in report.files],
    }


def stage_plugin(plugin_root: Path, destination: Path) -> PackageReport:
    report = inspect_plugin(plugin_root)
    if not report.ok:
        raise ValueError("plugin package preflight failed")
    target = destination.expanduser().resolve()
    if target.exists():
        raise FileExistsError(f"package destination already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    source = plugin_root.expanduser().resolve()
    with tempfile.TemporaryDirectory(prefix=".qa-auto-stage-", dir=target.parent) as temp:
        staged = Path(temp) / target.name
        for item in report.files:
            source_path = source / item.path
            staged_path = staged / item.path
            staged_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source_path, staged_path)
            staged_path.chmod(0o644)
        checksums = staged / PACKAGE_CHECKSUMS
        checksums.write_text(
            json.dumps(_checksum_payload(report), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        checksums.chmod(0o644)
        os.replace(staged, target)
    return verify_staged_plugin(target)


def verify_staged_plugin(staged_root: Path) -> PackageReport:
    root = staged_root.expanduser().resolve()
    checksums_path = root / PACKAGE_CHECKSUMS
    report = inspect_plugin(root)
    findings = list(report.findings)
    try:
        payload = _load_json(checksums_path)
        expected = payload.get("files")
        if not isinstance(expected, list):
            raise ValueError("checksum files must be a list")
        expected_records = {
            item["path"]: (item["sha256"], item["size"])
            for item in expected
            if isinstance(item, dict)
            and isinstance(item.get("path"), str)
            and isinstance(item.get("sha256"), str)
            and isinstance(item.get("size"), int)
        }
    except (OSError, ValueError, json.JSONDecodeError, TypeError):
        expected_records = {}
        findings.append("package checksum manifest is missing or invalid")
    actual_records = {item.path: (item.sha256, item.size) for item in report.files}
    if expected_records != actual_records:
        findings.append("package files do not match the checksum manifest")
    if expected_records and payload.get("package_digest") != report.package_digest:
        findings.append("package digest does not match the checksum manifest")
    allowed = set(actual_records) | {PACKAGE_CHECKSUMS}
    actual_files = {
        path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()
    }
    if actual_files != allowed:
        findings.append("staged package contains files outside the declared package set")
    return PackageReport(
        ok=not findings,
        plugin_name=report.plugin_name,
        plugin_version=report.plugin_version,
        package_digest=report.package_digest,
        files=report.files,
        findings=tuple(sorted(set(findings))),
    )


def verify_declared_plugin(staged_root: Path) -> PackageReport:
    """Verify a previous package against its own checksum manifest for safe recovery only."""
    root = staged_root.expanduser().resolve()
    findings: list[str] = []
    name: str | None = None
    version: str | None = None
    declared_digest: str | None = None
    records: list[PackageFile] = []
    expected_paths: set[str] = set()
    try:
        payload = _load_json(root / PACKAGE_CHECKSUMS)
        if payload.get("schema_version") != 1:
            raise ValueError("unsupported package checksum schema")
        raw_name = payload.get("plugin_name")
        raw_version = payload.get("plugin_version")
        raw_digest = payload.get("package_digest")
        raw_files = payload.get("files")
        if not isinstance(raw_name, str) or not isinstance(raw_version, str):
            raise ValueError("package identity is missing from checksum manifest")
        if not isinstance(raw_digest, str) or not isinstance(raw_files, list):
            raise ValueError("package digest or files are missing from checksum manifest")
        name = raw_name
        version = raw_version
        declared_digest = raw_digest
        for item in raw_files:
            if not isinstance(item, dict):
                raise ValueError("checksum file entries must be objects")
            raw_path = item.get("path")
            raw_sha256 = item.get("sha256")
            raw_size = item.get("size")
            if (
                not isinstance(raw_path, str)
                or not isinstance(raw_sha256, str)
                or not isinstance(raw_size, int)
            ):
                raise ValueError("checksum file entries are invalid")
            relative = PurePosixPath(raw_path)
            if (
                relative.is_absolute()
                or not relative.parts
                or relative.parts[0] in {"", ".", ".."}
                or ".." in relative.parts
                or raw_path in expected_paths
            ):
                raise ValueError("checksum manifest contains an unsafe or duplicate path")
            expected_paths.add(raw_path)
            path = root / Path(*relative.parts)
            if not path.is_file():
                findings.append(f"declared package file is missing: {raw_path}")
                continue
            unsafe = _safe_package_file(root, path)
            if unsafe is not None:
                findings.append(unsafe)
                continue
            findings.extend(_content_findings(root, path))
            record = _file_record(root, path)
            records.append(record)
            if record.sha256 != raw_sha256 or record.size != raw_size:
                findings.append(f"declared package file checksum changed: {raw_path}")
        manifest = _load_json(root / ".codex-plugin/plugin.json")
        if manifest.get("name") != name or manifest.get("version") != version:
            findings.append("plugin manifest identity does not match checksum manifest")
    except (OSError, ValueError, json.JSONDecodeError, TypeError) as exc:
        findings.append(f"package checksum manifest is missing or invalid: {type(exc).__name__}")

    actual_files = set()
    for path in root.rglob("*"):
        if not path.is_file() or path.name == PACKAGE_CHECKSUMS:
            continue
        actual_relative = path.relative_to(root)
        if "__pycache__" in actual_relative.parts and path.suffix == ".pyc":
            continue
        actual_files.add(actual_relative.as_posix())
    if actual_files != expected_paths:
        findings.append("package files do not match the declared checksum file set")
    records.sort(key=lambda item: item.path)
    calculated_digest = _package_digest(records) if records else None
    if calculated_digest != declared_digest:
        findings.append("package digest does not match the checksum manifest")
    return PackageReport(
        ok=not findings,
        plugin_name=name,
        plugin_version=version,
        package_digest=calculated_digest,
        files=tuple(records),
        findings=tuple(sorted(set(findings))),
    )


def _write_plugin_archive(
    root: Path,
    target: Path,
    *,
    declared_paths: tuple[str, ...] | None = None,
) -> Path:
    with tempfile.NamedTemporaryFile(
        prefix=".qa-auto-archive-", suffix=".zip", dir=target.parent, delete=False
    ) as temp:
        temporary_path = Path(temp.name)
    try:
        with zipfile.ZipFile(temporary_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            paths = (
                [root / path for path in declared_paths]
                if declared_paths is not None
                else [item for item in root.rglob("*") if item.is_file()]
            )
            for path in sorted(paths, key=lambda item: item.relative_to(root).as_posix()):
                archive_path = f"{root.name}/{path.relative_to(root).as_posix()}"
                info = zipfile.ZipInfo(archive_path, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o100644 << 16
                archive.writestr(info, path.read_bytes())
        os.replace(temporary_path, target)
    finally:
        temporary_path.unlink(missing_ok=True)
    return target


def build_plugin_archive(staged_root: Path, destination: Path) -> Path:
    report = verify_staged_plugin(staged_root)
    if not report.ok:
        raise ValueError("staged plugin verification failed")
    target = destination.expanduser().resolve()
    if target.exists():
        raise FileExistsError(f"archive destination already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    root = staged_root.expanduser().resolve()
    return _write_plugin_archive(root, target)


def build_plugin_recovery_archive(staged_root: Path, destination: Path) -> Path:
    report = verify_declared_plugin(staged_root)
    if not report.ok:
        raise ValueError("declared plugin recovery verification failed")
    target = destination.expanduser().resolve()
    if target.exists():
        raise FileExistsError(f"archive destination already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    root = staged_root.expanduser().resolve()
    declared_paths = (*(item.path for item in report.files), PACKAGE_CHECKSUMS)
    return _write_plugin_archive(root, target, declared_paths=declared_paths)


PackageVerifier = Callable[[Path], PackageReport]


def _restore_plugin_archive(
    archive_path: Path,
    destination: Path,
    verifier: PackageVerifier,
) -> PackageReport:
    archive_file = archive_path.expanduser().resolve()
    target = destination.expanduser().resolve()
    if target.exists():
        raise FileExistsError(f"restore destination already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".qa-auto-restore-", dir=target.parent) as temp:
        restored = Path(temp) / target.name
        with zipfile.ZipFile(archive_file) as archive:
            archive_root: str | None = None
            for info in archive.infolist():
                relative = PurePosixPath(info.filename)
                entry_type = (info.external_attr >> 16) & 0o170000
                if (
                    info.is_dir()
                    or relative.is_absolute()
                    or len(relative.parts) < 2
                    or relative.parts[0] in {"", ".", ".."}
                    or ".." in relative.parts
                    or entry_type == 0o120000
                ):
                    raise ValueError("archive contains an unsafe entry")
                if archive_root is None:
                    archive_root = relative.parts[0]
                elif relative.parts[0] != archive_root:
                    raise ValueError("archive contains multiple package roots")
                output_relative = Path(*relative.parts[1:])
                output = restored / output_relative
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_bytes(archive.read(info))
                output.chmod(0o644)
        report = verifier(restored)
        if not report.ok:
            raise ValueError("restored plugin verification failed")
        os.replace(restored, target)
    return verifier(target)


def restore_plugin_archive(archive_path: Path, destination: Path) -> PackageReport:
    return _restore_plugin_archive(archive_path, destination, verify_staged_plugin)


def restore_plugin_recovery_archive(
    archive_path: Path,
    destination: Path,
) -> PackageReport:
    return _restore_plugin_archive(archive_path, destination, verify_declared_plugin)


def verify_plugin_archive(archive_path: Path) -> PackageReport:
    with tempfile.TemporaryDirectory(prefix="qa-auto-verify-") as temp:
        return restore_plugin_archive(archive_path, Path(temp) / "qa-auto")


def verify_plugin_recovery_archive(archive_path: Path) -> PackageReport:
    with tempfile.TemporaryDirectory(prefix="qa-auto-recovery-verify-") as temp:
        return restore_plugin_recovery_archive(archive_path, Path(temp) / "qa-auto")
