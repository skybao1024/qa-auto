from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from qa_auto.packaging import (
    PACKAGE_CHECKSUMS,
    build_plugin_archive,
    inspect_plugin,
    restore_plugin_archive,
    stage_plugin,
    verify_plugin_archive,
    verify_staged_plugin,
)

ROOT = Path(__file__).resolve().parents[2]


def test_source_preflight_has_explicit_secret_free_distribution_set() -> None:
    report = inspect_plugin(ROOT)

    assert report.ok, report.findings
    assert report.plugin_name == "qa-auto"
    assert report.plugin_version is not None
    assert report.plugin_version.startswith("0.1.0+codex.")
    assert report.package_digest is not None
    paths = {item.path for item in report.files}
    assert ".codex-plugin/plugin.json" in paths
    assert ".mcp.json" in paths
    assert "docs/phase-5/README.md" in paths
    assert "src/qa_auto/packaging.py" in paths
    assert "qa-auto.yaml" not in paths
    assert not any("__pycache__" in path or path.startswith("tests/") for path in paths)


def test_stage_archive_and_restore_preserve_checksums(tmp_path: Path) -> None:
    staged = tmp_path / "stage" / "qa-auto"
    stage_report = stage_plugin(ROOT, staged)
    archive = build_plugin_archive(
        staged,
        tmp_path / "transport" / "qa-auto-plugin.zip",
    )
    restored = tmp_path / "restore" / "qa-auto"
    restored_report = restore_plugin_archive(archive, restored)

    assert stage_report.ok
    assert verify_staged_plugin(staged).ok
    assert verify_plugin_archive(archive).ok
    assert restored_report.ok
    assert restored_report.package_digest == stage_report.package_digest
    assert (restored / PACKAGE_CHECKSUMS).is_file()
    assert not (restored / "qa-auto.yaml").exists()


def test_deterministic_archives_have_identical_bytes(tmp_path: Path) -> None:
    first_stage = tmp_path / "one" / "qa-auto"
    second_stage = tmp_path / "two" / "qa-auto"
    stage_plugin(ROOT, first_stage)
    stage_plugin(ROOT, second_stage)
    first_archive = build_plugin_archive(first_stage, tmp_path / "one.zip")
    second_archive = build_plugin_archive(second_stage, tmp_path / "two.zip")

    assert first_archive.read_bytes() == second_archive.read_bytes()


def test_tamper_extra_file_and_existing_destinations_are_rejected(tmp_path: Path) -> None:
    staged = tmp_path / "qa-auto"
    stage_plugin(ROOT, staged)
    (staged / "README.md").write_text("tampered", encoding="utf-8")
    assert not verify_staged_plugin(staged).ok

    (staged / "unexpected.txt").write_text("extra", encoding="utf-8")
    report = verify_staged_plugin(staged)
    assert not report.ok
    assert "staged package contains files outside the declared package set" in report.findings

    with pytest.raises(FileExistsError):
        stage_plugin(ROOT, staged)
    existing_archive = tmp_path / "existing.zip"
    existing_archive.write_bytes(b"occupied")
    with pytest.raises(ValueError, match="verification failed"):
        build_plugin_archive(staged, existing_archive)


def test_secret_file_symlink_and_metadata_drift_fail_preflight(tmp_path: Path) -> None:
    staged = tmp_path / "qa-auto"
    stage_plugin(ROOT, staged)
    secret = staged / "skills" / "generate-test-cases" / ".env"
    secret.write_text('client_secret="not-for-distribution"\n', encoding="utf-8")
    report = inspect_plugin(staged)
    assert not report.ok
    assert any("sensitive runtime file" in finding for finding in report.findings)

    secret.unlink()
    link = staged / "skills" / "generate-test-cases" / "linked.md"
    try:
        link.symlink_to(staged / "README.md")
    except OSError:
        pytest.skip("symlinks are unavailable on this platform")
    report = inspect_plugin(staged)
    assert any("symbolic links" in finding for finding in report.findings)
    link.unlink()

    manifest_path = staged / ".codex-plugin" / "plugin.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["version"] = "9.9.9+codex.test"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    report = inspect_plugin(staged)
    assert "plugin and Python package base versions do not match" in report.findings


def test_missing_root_and_missing_required_file_report_findings(tmp_path: Path) -> None:
    missing = inspect_plugin(tmp_path / "missing")
    assert not missing.ok
    assert missing.findings == ("plugin root is not a directory",)

    staged = tmp_path / "qa-auto"
    stage_plugin(ROOT, staged)
    (staged / ".mcp.json").unlink()
    report = inspect_plugin(staged)
    assert not report.ok
    assert any("missing required package file" in finding for finding in report.findings)
    assert any("package metadata is invalid" in finding for finding in report.findings)


def test_archive_path_traversal_and_multiple_roots_are_rejected(tmp_path: Path) -> None:
    traversal = tmp_path / "traversal.zip"
    with zipfile.ZipFile(traversal, "w") as archive:
        archive.writestr("qa-auto/../outside", "unsafe")
    with pytest.raises(ValueError, match="unsafe entry"):
        restore_plugin_archive(traversal, tmp_path / "traversal-restore")

    multiple = tmp_path / "multiple.zip"
    with zipfile.ZipFile(multiple, "w") as archive:
        archive.writestr("qa-auto/README.md", "one")
        archive.writestr("other/README.md", "two")
    with pytest.raises(ValueError, match="multiple package roots"):
        restore_plugin_archive(multiple, tmp_path / "multiple-restore")
