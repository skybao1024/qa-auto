from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from qa_auto.cases.canonical import content_fingerprint
from qa_auto.cases.models import CaseAsset, TestCase

CASE_ASSET_SUFFIX = ".case.yaml"
MAX_CASE_ASSET_BYTES = 1_000_000


class CaseAssetError(ValueError):
    pass


def _safe_relative_path(value: str | Path) -> Path:
    path = Path(value)
    if path.is_absolute() or not path.parts or any(part in {"", ".", ".."} for part in path.parts):
        raise CaseAssetError("case asset path must be a safe relative path")
    return path


class CaseAssetStore:
    def __init__(self, project_root: Path, directory: str = "qa-cases") -> None:
        self.project_root = project_root.resolve()
        relative_directory = _safe_relative_path(directory)
        self.root = (self.project_root / relative_directory).resolve()
        if not self.root.is_relative_to(self.project_root):
            raise CaseAssetError("case asset directory escapes the project root")

    def resolve(self, relative_path: str | Path) -> Path:
        relative = _safe_relative_path(relative_path)
        if not relative.as_posix().endswith(CASE_ASSET_SUFFIX):
            raise CaseAssetError(f"case asset must end with {CASE_ASSET_SUFFIX}")
        candidate = (self.root / relative).resolve()
        if not candidate.is_relative_to(self.root):
            raise CaseAssetError("case asset path escapes the configured asset directory")
        return candidate

    def write(self, test_case: TestCase, relative_path: str | Path | None = None) -> Path:
        target = self.resolve(relative_path or f"{test_case.local_case_id}{CASE_ASSET_SUFFIX}")
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink():
            raise CaseAssetError("refusing to overwrite a symlinked case asset")
        asset = CaseAsset(
            content_fingerprint=content_fingerprint(test_case),
            case=test_case,
        )
        target.write_text(
            yaml.safe_dump(
                asset.model_dump(mode="json"),
                allow_unicode=True,
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        return target

    def read(self, relative_path: str | Path) -> TestCase:
        target = self.resolve(relative_path)
        if not target.is_file():
            raise CaseAssetError("case asset does not exist")
        if target.stat().st_size > MAX_CASE_ASSET_BYTES:
            raise CaseAssetError("case asset exceeds the size limit")
        try:
            raw: Any = yaml.safe_load(target.read_text(encoding="utf-8"))
            asset = CaseAsset.model_validate(raw)
        except (OSError, UnicodeError, yaml.YAMLError, ValidationError) as exc:
            raise CaseAssetError("case asset is invalid") from exc
        actual = content_fingerprint(asset.case)
        if actual != asset.content_fingerprint:
            raise CaseAssetError("case asset fingerprint does not match its content")
        return asset.case

    def load_all(self, relative_paths: list[str] | None = None) -> list[TestCase]:
        if relative_paths is None:
            if not self.root.exists():
                return []
            paths = sorted(
                path.relative_to(self.root).as_posix()
                for path in self.root.rglob(f"*{CASE_ASSET_SUFFIX}")
                if path.is_file()
            )
        else:
            paths = relative_paths
        cases = [self.read(path) for path in paths]
        identifiers = [item.local_case_id for item in cases]
        if len(set(identifiers)) != len(identifiers):
            raise CaseAssetError("local_case_id must be unique across selected assets")
        return sorted(cases, key=lambda item: item.local_case_id)
