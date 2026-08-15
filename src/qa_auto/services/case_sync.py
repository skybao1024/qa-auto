from __future__ import annotations

from pathlib import Path

from qa_auto.auth.connection import ConnectionManager
from qa_auto.cases.assets import CaseAssetStore
from qa_auto.cases.models import CaseSyncPreviewResult
from qa_auto.cases.sync import build_case_sync_preview
from qa_auto.config import load_config
from qa_auto.pingcode.client import PingCodeClient
from qa_auto.pingcode.schemas import LibraryReference
from qa_auto.services.read_tools import QaAutoReadService
from qa_auto.storage.database import Database


class QaAutoCaseSyncService:
    def __init__(
        self,
        connection_manager: ConnectionManager,
        database: Database,
        project_root: Path,
        *,
        connection_id: str = "default",
    ) -> None:
        self.project_root = project_root.resolve()
        self.database = database
        self.read_service = QaAutoReadService(
            connection_manager,
            self.project_root,
            connection_id=connection_id,
        )

    async def preview(self, asset_paths: list[str] | None = None) -> CaseSyncPreviewResult:
        config_path = self.project_root / "qa-auto.yaml"
        if not config_path.exists():
            return self._blocked(0, "QA_AUTO_CONFIG_NOT_FOUND")
        config = load_config(config_path)
        store = CaseAssetStore(self.project_root, config.cases.directory)
        local_cases = store.load_all(asset_paths)
        project_id = config.pingcode.project_id
        library_id = config.pingcode.test_library_id
        reasons: list[str] = []
        if project_id is None:
            reasons.append("PINGCODE_PROJECT_NOT_CONFIGURED")
        if library_id is None:
            reasons.append("PINGCODE_TEST_LIBRARY_NOT_CONFIGURED")
        if reasons:
            return CaseSyncPreviewResult(
                status="blocked",
                local_case_count=len(local_cases),
                blocked_reasons=reasons,
            )
        assert project_id is not None
        assert library_id is not None

        async with PingCodeClient(await self.read_service.access_token()) as client:
            visible_libraries = [
                LibraryReference.model_validate(item)
                async for item in client.iter_pages("/v1/testhub/libraries")
            ]
            if not any(item.id == library_id for item in visible_libraries):
                return self._blocked(
                    len(local_cases),
                    "CONFIGURED_TEST_LIBRARY_NOT_VISIBLE",
                )
            remote_cases = [item async for item in client.iter_test_cases(library_id)]

        mappings = self.database.list_case_mappings(project_id, library_id)
        preview = build_case_sync_preview(
            project_id=project_id,
            library_id=library_id,
            local_cases=local_cases,
            remote_cases=remote_cases,
            mappings=mappings,
        )
        return CaseSyncPreviewResult(
            status="ready",
            local_case_count=len(local_cases),
            remote_case_count=len(remote_cases),
            preview=preview,
        )

    @staticmethod
    def _blocked(local_case_count: int, reason: str) -> CaseSyncPreviewResult:
        return CaseSyncPreviewResult(
            status="blocked",
            local_case_count=local_case_count,
            blocked_reasons=[reason],
        )
