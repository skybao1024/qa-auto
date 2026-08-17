from __future__ import annotations

import base64
import hashlib
import html
import json
import re
import struct
from collections import Counter, OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Literal, Protocol, cast
from urllib.parse import urlsplit

import httpx
from pydantic import SecretStr

from qa_auto.auth.client_credentials import PingCodeClientCredentialsIssuer, TokenIssueError
from qa_auto.auth.keychain import CredentialStore, TokenStoreError
from qa_auto.auth.tokens import AccessToken, ClientCredentials
from qa_auto.config_v2 import ConfigV2Error, PingCodeLocalConfigV2, pingcode_local_config
from qa_auto.defects.fingerprint import normalize_failure_summary
from qa_auto.domain.models import QaErrorCode
from qa_auto.pingcode.client import PINGCODE_RESOURCE_ID, PingCodeClient
from qa_auto.pingcode.errors import PingCodeError, error_code_for
from qa_auto.runtime import RuntimeContext
from qa_auto.security.redaction import redact_text
from qa_auto.services.case_lifecycle import CaseLifecycleError, load_case_index
from qa_auto.services.pingcode_bug_schema_v2 import (
    PingCodeBugPriorityV2,
    PingCodeBugPropertyV2,
    PingCodeBugSchemaResultV2,
    PingCodeBugSchemaServiceV2,
)
from qa_auto.storage.database import Database
from qa_auto.web.execution import WebRunExecutionError, WebRunExecutionService

BugDecision = Literal["create", "update", "skip"]
BugSubmissionErrorCode = Literal[
    "RUN_NOT_FOUND",
    "REPORT_INCOMPLETE",
    "AUTH_REQUIRED",
    "AUTHORIZATION_REQUIRED",
    "PERMISSION_DENIED",
    "BUG_SCHEMA_AMBIGUOUS",
    "VALIDATION_FAILED",
    "SECRET_REDACTION_FAILED",
    "SCOPE_MISMATCH",
    "REMOTE_ERROR",
    "REMOTE_CONFLICT",
    "RECOVERY_REQUIRED",
]

MAX_PREVIEWS = 128
MAX_REMOTE_CANDIDATES = 20
MAX_SEARCH_PAGES = 5
MAX_ARTIFACT_BYTES = 8_388_608
MAX_SCREENSHOT_BYTES = 4_194_304
MAX_SCREENSHOTS_PER_FAILURE = 5
MAX_SCREENSHOT_PIXELS = 40_000_000
MAX_DESCRIPTION_CHARS = 20_000
MAX_INLINE_RICH_DESCRIPTION_CHARS = 2_500_000
MAX_ATTACHMENT_DOWNLOAD_URL_CHARS = 4_096
PREVIEW_LIFETIME = timedelta(minutes=15)
SAFE_REMOTE_ID = re.compile(r"^[0-9a-f]{24}$", re.IGNORECASE)
DEFAULT_PRIORITY_LABELS = {
    "P0": "最高",
    "P1": "较高",
    "P2": "普通",
    "P3": "较低",
}
DEFAULT_SEVERITY_LABELS = {
    "P0": "致命",
    "P1": "严重",
    "P2": "一般",
    "P3": "轻微",
}
DEFAULT_REAPPEAR_PROBABILITY = "必现"
PNG_DATA_URL_PREFIX = "data:image/png;base64,"
INLINE_ATTACHMENT_FALLBACK_TEXT = "其余失败截图请在附件区域查看。"
_RICH_DESCRIPTION_TRUST_MARKER = object()
_MANAGED_PREVIEW_HEADING = "【QA Auto 失败截图预览】"
_LEGACY_MANAGED_PREVIEW_HEADING = "【失败截图预览】"
_MANAGED_HTML_IMAGE_BLOCK = re.compile(
    r"<p>\s*<img\b(?=[^>]*\balt=(?P<quote>[\"'])"
    r"(?:QA Auto 失败截图\s*-\s*)?QA-Auto-[^\"'<>]+\.png(?P=quote))"
    r"[^>]*?/?>\s*</p>",
    re.IGNORECASE | re.DOTALL,
)
_MANAGED_MARKDOWN_IMAGE = re.compile(
    r"!?\[(?:QA Auto 失败截图\s*-\s*)?QA-Auto-[^\]\r\n]+\.png\]"
    r"\([^\r\n]+\)",
    re.IGNORECASE,
)
_MANAGED_PREVIEW_HEADING_BLOCK = re.compile(
    r"<p>\s*<strong>\s*【(?:QA Auto )?失败截图预览】\s*</strong>\s*</p>",
    re.IGNORECASE,
)
_MANAGED_FALLBACK_BLOCK = re.compile(
    rf"<p>\s*{re.escape(INLINE_ATTACHMENT_FALLBACK_TEXT)}\s*</p>",
)


class _RichTextImageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.sources: list[str] = []
        self.has_origin_url = False

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        if tag.casefold() != "img":
            return
        for name, value in attrs:
            if name.casefold() == "originurl":
                self.has_origin_url = True
            if name.casefold() == "src" and value is not None:
                self.sources.append(value)


@dataclass(frozen=True)
class _ValidatedInlineRichDescription:
    value: str = field(repr=False)
    managed_suffix: str = field(repr=False)
    inline_checksums: tuple[str, ...]
    inline_count: int
    attachment_only_count: int
    state: Literal["embedded", "partial_inline", "attachment_only"]
    _trust_marker: object = field(repr=False, compare=False)


def _png_data_url_checksum(source: str) -> str | None:
    if not source.startswith(PNG_DATA_URL_PREFIX):
        return None
    encoded = source.removeprefix(PNG_DATA_URL_PREFIX)
    try:
        content = base64.b64decode(encoded, validate=True)
    except ValueError:
        return None
    if (
        not content.startswith(b"\x89PNG\r\n\x1a\n")
        or len(content) > MAX_SCREENSHOT_BYTES
    ):
        return None
    return hashlib.sha256(content).hexdigest()


class PingCodeBugSubmissionError(RuntimeError):
    def __init__(
        self,
        code: BugSubmissionErrorCode,
        message: str,
        *,
        recovery: str,
    ) -> None:
        self.code = code
        self.message = message
        self.recovery = recovery
        super().__init__(f"{code}: {message} Recovery: {recovery}")


class BugSchemaProvider(Protocol):
    async def discover(self, *, refresh: bool = False) -> PingCodeBugSchemaResultV2: ...


class PingCodeBugSubmissionGateway(Protocol):
    async def issue_access_token(self, credentials: ClientCredentials) -> AccessToken: ...

    async def search_work_items(
        self,
        access_token: SecretStr,
        project_id: str,
        keywords: str,
    ) -> tuple[dict[str, Any], ...]: ...

    async def create_work_item(
        self,
        access_token: SecretStr,
        payload: dict[str, Any],
    ) -> dict[str, Any]: ...

    async def upload_work_item_attachment(
        self,
        access_token: SecretStr,
        work_item_id: str,
        *,
        title: str,
        content: bytes,
        mime_type: str,
    ) -> dict[str, Any]: ...

    async def update_work_item_description(
        self,
        access_token: SecretStr,
        work_item_id: str,
        description: _ValidatedInlineRichDescription,
    ) -> dict[str, Any]: ...

    async def get_work_item(
        self,
        access_token: SecretStr,
        work_item_id: str,
    ) -> dict[str, Any]: ...

    async def close(self) -> None: ...


class HttpPingCodeBugSubmissionGateway:
    """Use frozen search/create/PNG/update endpoints plus exact work-item read-back."""

    def __init__(
        self,
        base_url: str,
        *,
        client: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        parts = urlsplit(base_url)
        if (
            parts.scheme != "https"
            or parts.hostname is None
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
        ):
            raise ValueError("PingCode base URL is not safe for credentials")
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=30.0,
            follow_redirects=False,
        )
        self._issuer = PingCodeClientCredentialsIssuer(client=self._client)
        self._sleep = sleep

    async def issue_access_token(self, credentials: ClientCredentials) -> AccessToken:
        return await self._issuer.issue(credentials)

    def _client_for(self, access_token: SecretStr) -> PingCodeClient:
        options: dict[str, object] = {
            "client": self._client,
            "max_attempts": 1,
        }
        if self._sleep is not None:
            options["sleep"] = self._sleep
        return PingCodeClient(access_token, **options)  # type: ignore[arg-type]

    async def search_work_items(
        self,
        access_token: SecretStr,
        project_id: str,
        keywords: str,
    ) -> tuple[dict[str, Any], ...]:
        client = self._client_for(access_token)
        results: list[dict[str, Any]] = []
        for page_index in range(MAX_SEARCH_PAGES):
            payload = await client.request(
                "POST",
                "/v1/pjm/work_items/search",
                json_body={
                    "mode": "query",
                    "payload": {
                        "filter": {"project.id": {"in": [project_id]}},
                        "keywords": keywords,
                        "include_deleted": False,
                        "include_archived": False,
                        "page_size": 100,
                        "page_index": page_index,
                    },
                },
            )
            if not isinstance(payload, Mapping) or not isinstance(payload.get("values"), list):
                raise ValueError("PingCode returned an invalid work item search response")
            values = payload["values"]
            results.extend(item for item in values if isinstance(item, dict))
            total = payload.get("total")
            if not isinstance(total, int) or total < 0:
                raise ValueError("PingCode returned an invalid work item search total")
            if len(results) >= total or not values:
                return tuple(results)
        raise ValueError("PingCode work item search exceeded the bounded page limit")

    async def create_work_item(
        self,
        access_token: SecretStr,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        description = payload.get("description")
        if (
            not isinstance(description, str)
            or not description
            or len(description) > MAX_DESCRIPTION_CHARS
        ):
            raise ValueError("work item source description is invalid")
        response = await self._client_for(access_token).request(
            "POST",
            "/v1/project/work_items",
            json_body=payload,
        )
        if not isinstance(response, dict):
            raise ValueError("PingCode returned an invalid Bug create response")
        return response

    async def upload_work_item_attachment(
        self,
        access_token: SecretStr,
        work_item_id: str,
        *,
        title: str,
        content: bytes,
        mime_type: str,
    ) -> dict[str, Any]:
        if PINGCODE_RESOURCE_ID.fullmatch(work_item_id) is None:
            raise ValueError("work item attachment target is invalid")
        if mime_type != "image/png" or not title.endswith(".png"):
            raise ValueError("only PNG failure screenshots may be uploaded")
        try:
            response = await self._client.request(
                "POST",
                "/v1/attachments",
                params={
                    "principal_type": "work_item",
                    "principal_id": work_item_id,
                },
                data={"title": title},
                files={"file": (title, content, mime_type)},
                headers={
                    "Authorization": f"Bearer {access_token.get_secret_value()}",
                    "Accept": "application/json",
                },
            )
        except httpx.TransportError as exc:
            raise PingCodeError(error_code_for(503, None), status_code=503) from exc
        if not response.is_success:
            remote_code: str | None = None
            try:
                payload = response.json()
            except ValueError:
                payload = None
            if isinstance(payload, Mapping) and payload.get("code") is not None:
                remote_code = str(payload["code"])
            raise PingCodeError(
                error_code_for(response.status_code, remote_code),
                status_code=response.status_code,
                remote_code=remote_code,
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise ValueError("PingCode returned an invalid attachment response") from exc
        if not isinstance(payload, dict):
            raise ValueError("PingCode returned an invalid attachment response")
        return payload

    async def update_work_item_description(
        self,
        access_token: SecretStr,
        work_item_id: str,
        description: _ValidatedInlineRichDescription,
    ) -> dict[str, Any]:
        if PINGCODE_RESOURCE_ID.fullmatch(work_item_id) is None:
            raise ValueError("work item description target is invalid")
        if not isinstance(description, _ValidatedInlineRichDescription):
            raise ValueError("work item rich description is not internally validated")
        if description._trust_marker is not _RICH_DESCRIPTION_TRUST_MARKER:
            raise ValueError("work item rich description is not internally validated")
        expected_state: Literal["embedded", "partial_inline", "attachment_only"]
        if description.inline_count == 0:
            expected_state = "attachment_only"
        elif description.attachment_only_count:
            expected_state = "partial_inline"
        else:
            expected_state = "embedded"
        parser = _RichTextImageParser()
        parser.feed(description.managed_suffix)
        parser.close()
        if (
            not description.value
            or not description.managed_suffix
            or not description.value.endswith(description.managed_suffix)
            or len(description.value) > MAX_INLINE_RICH_DESCRIPTION_CHARS
            or description.inline_count < 0
            or description.attachment_only_count < 0
            or description.state != expected_state
            or len(description.inline_checksums) != description.inline_count
            or tuple(
                _png_data_url_checksum(source) for source in parser.sources
            )
            != description.inline_checksums
            or parser.has_origin_url
            or "![" in description.managed_suffix
        ):
            raise ValueError("work item rich description is invalid")
        response = await self._client_for(access_token).request(
            "PATCH",
            "/v1/project/work_items",
            json_body={
                "ids": [work_item_id],
                "property_name": "description",
                "property_value": description.value,
            },
        )
        if not isinstance(response, dict):
            raise ValueError("PingCode returned an invalid description update response")
        return response

    async def get_work_item(
        self,
        access_token: SecretStr,
        work_item_id: str,
    ) -> dict[str, Any]:
        if PINGCODE_RESOURCE_ID.fullmatch(work_item_id) is None:
            raise ValueError("work item read target is invalid")
        response = await self._client_for(access_token).request(
            "GET",
            f"/v1/project/work_items/{work_item_id}",
        )
        if not isinstance(response, dict):
            raise ValueError("PingCode returned an invalid work item response")
        return response

    async def close(self) -> None:
        await self._issuer.close()
        if self._owns_client:
            await self._client.aclose()


GatewayFactory = Callable[[str], PingCodeBugSubmissionGateway]


@dataclass(frozen=True)
class _ScreenshotEvidence:
    ref: str
    title: str
    checksum: str
    size: int
    mime_type: Literal["image/png"] = "image/png"

    def public_dict(self) -> dict[str, object]:
        return {
            "ref": self.ref,
            "title": self.title,
            "checksum": self.checksum,
            "size": self.size,
            "mime_type": self.mime_type,
        }


@dataclass(frozen=True)
class _FailureGroup:
    case_id: str
    case_title: str
    status: Literal["failed", "error"]
    fingerprint: str
    summary: str
    environment: str
    case_priority: Literal["P0", "P1", "P2", "P3"]
    request_title: str
    request_description: str
    replay_steps: str
    evidence_ref: str
    screenshots: tuple[_ScreenshotEvidence, ...]
    idempotency_key: str

    def public_dict(self) -> dict[str, object]:
        return {
            "case_id": self.case_id,
            "case_title": self.case_title,
            "status": self.status,
            "fingerprint": self.fingerprint,
            "summary": self.summary,
            "environment": self.environment,
            "case_priority": self.case_priority,
            "evidence_ref": self.evidence_ref,
            "screenshots": [item.public_dict() for item in self.screenshots],
        }


@dataclass(frozen=True)
class _SubmissionPreview:
    preview_id: str
    scope_digest: str
    run_id: str
    project_id: str
    creates: tuple[dict[str, object], ...]
    updates: tuple[_ExistingBugUpdatePreview, ...]
    skips: tuple[dict[str, object], ...]
    evidence_refs: tuple[str, ...]
    raw_checksum: str
    config_checksum: str
    expires_at: datetime


@dataclass(frozen=True)
class _ExistingBugUpdatePreview:
    case_id: str
    case_title: str
    status: Literal["failed", "error"]
    fingerprint: str
    remote_work_item_id: str = field(repr=False)
    remote_identifier: str | None
    remote_title: str
    existing_description: str = field(repr=False)
    existing_description_sha256: str
    existing_description_chars: int
    evidence_ref: str
    screenshots: tuple[dict[str, object], ...]

    def public_dict(self) -> dict[str, object]:
        return {
            "case_id": self.case_id,
            "case_title": self.case_title,
            "status": self.status,
            "fingerprint": self.fingerprint,
            "remote_identifier": self.remote_identifier,
            "remote_title": self.remote_title,
            "existing_description_chars": self.existing_description_chars,
            "preserves_existing_description": True,
            "mutation": "replace_qa_auto_failure_preview_and_attach_current_pngs",
            "evidence_ref": self.evidence_ref,
            "screenshots": list(self.screenshots),
        }

    def scope_dict(self) -> dict[str, object]:
        return {
            **self.public_dict(),
            "remote_work_item_id": self.remote_work_item_id,
            "existing_description_sha256": self.existing_description_sha256,
        }


_PREVIEWS: OrderedDict[tuple[str, str], _SubmissionPreview] = OrderedDict()
_RESULTS: dict[tuple[str, str], dict[str, object]] = {}


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _digest(value: object) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _checksum_file(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise PingCodeBugSubmissionError(
            "REPORT_INCOMPLETE",
            "a required local run artifact is missing or unsafe",
            recovery="generate the complete local report before preparing PingCode Bugs",
        )
    try:
        if path.stat().st_size > MAX_ARTIFACT_BYTES:
            raise OSError("artifact too large")
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(65_536), b""):
                digest.update(block)
        return digest.hexdigest()
    except OSError as exc:
        raise PingCodeBugSubmissionError(
            "REPORT_INCOMPLETE",
            "a required local run artifact cannot be read safely",
            recovery="repair or regenerate the complete local run report",
        ) from exc


def _screenshot_evidence(
    workspace_root: Path,
    run_dir: Path,
    case_id: str,
    step_id: str,
    reference: str,
) -> _ScreenshotEvidence:
    relative = Path(reference)
    if (
        "\\" in reference
        or relative.is_absolute()
        or len(relative.parts) < 2
        or relative.parts[0] != "evidence"
        or any(part in {"", ".", ".."} for part in relative.parts)
        or relative.suffix.casefold() != ".png"
    ):
        raise PingCodeBugSubmissionError(
            "REPORT_INCOMPLETE",
            "a failed result references an unsafe screenshot",
            recovery="rerun the failed case and capture a bounded PNG screenshot",
        )
    path = run_dir / relative
    try:
        resolved = path.resolve(strict=True)
        evidence_root = (run_dir / "evidence").resolve(strict=True)
        size = resolved.stat().st_size
        with resolved.open("rb") as stream:
            header = stream.read(24)
    except (OSError, RuntimeError) as exc:
        raise PingCodeBugSubmissionError(
            "REPORT_INCOMPLETE",
            "a failed result screenshot is missing or unreadable",
            recovery="rerun the failed case and preserve its local screenshot",
        ) from exc
    if (
        path.is_symlink()
        or not resolved.is_file()
        or not resolved.is_relative_to(evidence_root)
        or not resolved.is_relative_to(workspace_root)
        or size < 24
        or size > MAX_SCREENSHOT_BYTES
        or header[:8] != b"\x89PNG\r\n\x1a\n"
        or header[12:16] != b"IHDR"
    ):
        raise PingCodeBugSubmissionError(
            "REPORT_INCOMPLETE",
            "a failed result screenshot is not a safe bounded PNG",
            recovery="rerun the failed case and capture a bounded PNG screenshot",
        )
    width, height = struct.unpack(">II", header[16:24])
    if (
        width < 1
        or height < 1
        or width > 16_384
        or height > 16_384
        or width * height > MAX_SCREENSHOT_PIXELS
    ):
        raise PingCodeBugSubmissionError(
            "REPORT_INCOMPLETE",
            "a failed result screenshot has unsafe dimensions",
            recovery="rerun the failed case and capture the current viewport",
        )
    checksum = _checksum_file(resolved)
    workspace_ref = resolved.relative_to(workspace_root).as_posix()
    safe_case = re.sub(r"[^A-Za-z0-9._-]+", "-", case_id)[:64]
    safe_step = re.sub(r"[^A-Za-z0-9._-]+", "-", step_id)[:64]
    return _ScreenshotEvidence(
        ref=workspace_ref,
        title=f"QA-Auto-{safe_case}-{safe_step}-failure-{checksum[:12]}.png",
        checksum=f"sha256:{checksum}",
        size=size,
    )


def _read_screenshot_bytes(
    workspace_root: Path,
    screenshot: Mapping[str, object],
) -> bytes:
    reference = screenshot.get("ref")
    checksum = screenshot.get("checksum")
    size = screenshot.get("size")
    mime_type = screenshot.get("mime_type")
    if (
        not isinstance(reference, str)
        or not isinstance(checksum, str)
        or type(size) is not int
        or mime_type != "image/png"
    ):
        raise PingCodeBugSubmissionError(
            "SCOPE_MISMATCH",
            "a confirmed failure screenshot no longer matches its preview",
            recovery="prepare a fresh Bug submission from the immutable failed run",
        )
    relative = Path(reference)
    path = workspace_root / relative
    try:
        resolved = path.resolve(strict=True)
        content = resolved.read_bytes()
    except (OSError, RuntimeError) as exc:
        raise PingCodeBugSubmissionError(
            "SCOPE_MISMATCH",
            "a confirmed failure screenshot is missing or unreadable",
            recovery="prepare a fresh Bug submission from the immutable failed run",
        ) from exc
    if (
        "\\" in reference
        or relative.is_absolute()
        or path.is_symlink()
        or not resolved.is_file()
        or not resolved.is_relative_to(workspace_root)
        or not reference.startswith("qa-tests/runs/")
        or len(content) != size
        or f"sha256:{hashlib.sha256(content).hexdigest()}" != checksum
        or len(content) > MAX_SCREENSHOT_BYTES
        or content[:8] != b"\x89PNG\r\n\x1a\n"
    ):
        raise PingCodeBugSubmissionError(
            "SCOPE_MISMATCH",
            "a confirmed failure screenshot changed after preview",
            recovery="prepare a fresh Bug submission from the immutable failed run",
        )
    return content


def _read_json(path: Path) -> dict[str, Any]:
    _checksum_file(path)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PingCodeBugSubmissionError(
            "REPORT_INCOMPLETE",
            "a required local run artifact is invalid",
            recovery="repair or regenerate the complete local run report",
        ) from exc
    if not isinstance(value, dict):
        raise PingCodeBugSubmissionError(
            "REPORT_INCOMPLETE",
            "a required local run artifact is not an object",
            recovery="repair or regenerate the complete local run report",
        )
    return value


def _reference_id(value: object) -> str | None:
    if not isinstance(value, Mapping):
        return None
    identifier = value.get("id")
    return identifier if isinstance(identifier, str) else None


def _safe_remote_candidate(
    value: dict[str, Any],
    *,
    project_id: str,
    bug_type_id: str,
    fingerprint: str,
) -> dict[str, str] | None:
    identifier = value.get("id")
    if not isinstance(identifier, str) or SAFE_REMOTE_ID.fullmatch(identifier) is None:
        return None
    if _reference_id(value.get("project")) != project_id:
        return None
    if _reference_id(value.get("type")) != bug_type_id:
        return None
    title = value.get("title")
    description = value.get("description")
    searchable = "\n".join(item for item in (title, description) if isinstance(item, str))
    if fingerprint not in searchable:
        return None
    remote_identifier = value.get("identifier")
    result = {
        "id": identifier,
        "title": redact_text(title)[:255] if isinstance(title, str) else "PingCode Bug",
    }
    if isinstance(remote_identifier, str):
        result["identifier"] = redact_text(remote_identifier)[:128]
    return result


def _mapped_remote_error(exc: PingCodeError) -> BugSubmissionErrorCode:
    if exc.code in {QaErrorCode.AUTH_REQUIRED, QaErrorCode.AUTH_EXPIRED}:
        return "AUTH_REQUIRED"
    if exc.code is QaErrorCode.PERMISSION_DENIED:
        return "PERMISSION_DENIED"
    if exc.code is QaErrorCode.REMOTE_CONFLICT:
        return "REMOTE_CONFLICT"
    return "REMOTE_ERROR"


def _normalized_label(value: str) -> str:
    return " ".join(value.split()).casefold()


def _named_id(
    values: tuple[PingCodeBugPriorityV2, ...],
    label: str,
) -> str | None:
    expected = _normalized_label(label)
    matches = [item.id for item in values if _normalized_label(item.name) == expected]
    return matches[0] if len(matches) == 1 else None


def _property(
    schema: PingCodeBugSchemaResultV2,
    config: PingCodeLocalConfigV2,
    semantic_name: str,
    expected_type: str,
) -> PingCodeBugPropertyV2 | None:
    identifier = config.field_mappings.get(semantic_name, semantic_name)
    matches = [
        item
        for item in schema.properties
        if item.id == identifier and item.type.casefold() == expected_type.casefold()
    ]
    return matches[0] if len(matches) == 1 else None


def _option_id(property_value: PingCodeBugPropertyV2, label: str) -> str | None:
    expected = _normalized_label(label)
    matches = [
        item.id
        for item in property_value.options
        if _normalized_label(item.text) == expected
    ]
    return matches[0] if len(matches) == 1 else None


def _submission_fields(
    group: _FailureGroup,
    schema: PingCodeBugSchemaResultV2,
    config: PingCodeLocalConfigV2,
) -> tuple[dict[str, object], dict[str, object]]:
    fields: dict[str, object] = {}
    properties: dict[str, object] = {}
    resolved: list[dict[str, str]] = []
    unresolved: list[dict[str, str]] = []
    omitted: list[dict[str, str]] = []

    priority_label = config.bug_defaults.priority_by_case.get(
        group.case_priority,
        DEFAULT_PRIORITY_LABELS[group.case_priority],
    )
    priority_id = _named_id(schema.priorities, priority_label)
    if priority_id is None:
        unresolved.append(
            {
                "field": "priority",
                "requested_label": priority_label,
                "reason": "实时优先级列表中没有唯一精确匹配",
            }
        )
    else:
        fields["priority_id"] = priority_id
        resolved.append({"field": "priority", "label": priority_label, "id": priority_id})

    replay_property = _property(schema, config, "replay_step", "textarea")
    if replay_property is None:
        unresolved.append(
            {
                "field": "replay_step",
                "requested_label": "重现步骤",
                "reason": "实时 Bug 属性中没有配置的 textarea 字段",
            }
        )
    else:
        properties[replay_property.id] = group.replay_steps
        resolved.append(
            {
                "field": "replay_step",
                "label": replay_property.name,
                "id": replay_property.id,
            }
        )

    severity_label = config.bug_defaults.severity_by_case.get(
        group.case_priority,
        DEFAULT_SEVERITY_LABELS[group.case_priority],
    )
    severity_property = _property(schema, config, "severity", "select")
    severity_id = (
        _option_id(severity_property, severity_label) if severity_property is not None else None
    )
    if severity_property is None or severity_id is None:
        unresolved.append(
            {
                "field": "severity",
                "requested_label": severity_label,
                "reason": "实时严重程度选项中没有唯一精确匹配",
            }
        )
    else:
        properties[severity_property.id] = severity_id
        resolved.append({"field": "severity", "label": severity_label, "id": severity_id})

    probability_label = config.bug_defaults.reappear_probability or DEFAULT_REAPPEAR_PROBABILITY
    probability_property = _property(
        schema,
        config,
        "reappear_probability",
        "select",
    )
    probability_id = (
        _option_id(probability_property, probability_label)
        if probability_property is not None
        else None
    )
    if probability_property is None or probability_id is None:
        unresolved.append(
            {
                "field": "reappear_probability",
                "requested_label": probability_label,
                "reason": "实时复现概率选项中没有唯一精确匹配",
            }
        )
    else:
        properties[probability_property.id] = probability_id
        resolved.append(
            {
                "field": "reappear_probability",
                "label": probability_label,
                "id": probability_id,
            }
        )

    if properties:
        fields["properties"] = properties
    if config.bug_defaults.assignee_id is None:
        omitted.append(
            {
                "field": "assignee",
                "reason": "未配置负责人; 企业应用凭据不能安全推断具体成员",
            }
        )
    else:
        fields["assignee_id"] = config.bug_defaults.assignee_id
        resolved.append(
            {
                "field": "assignee",
                "label": "configured member",
                "id": config.bug_defaults.assignee_id,
            }
        )
    if config.bug_defaults.parent_id is None:
        omitted.append(
            {
                "field": "parent",
                "reason": "本地需求没有可验证的 PingCode 父工作项 ID",
            }
        )
    else:
        fields["parent_id"] = config.bug_defaults.parent_id
        resolved.append(
            {
                "field": "parent",
                "label": "configured work item",
                "id": config.bug_defaults.parent_id,
            }
        )
    return fields, {
        "resolved": resolved,
        "unresolved": unresolved,
        "omitted": omitted,
    }


class PingCodeBugSubmissionServiceV2:
    def __init__(
        self,
        context: RuntimeContext,
        credential_store: CredentialStore,
        database: Database,
        *,
        schema_provider: BugSchemaProvider | None = None,
        gateway_factory: GatewayFactory = HttpPingCodeBugSubmissionGateway,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.context = context
        self.credential_store = credential_store
        self.database = database
        self.schema_provider = schema_provider or PingCodeBugSchemaServiceV2(
            context,
            credential_store,
        )
        self.gateway_factory = gateway_factory
        self.clock = clock or (lambda: datetime.now(UTC))
        self.web_runs = WebRunExecutionService(context)

    @property
    def _workspace_key(self) -> str:
        return str(self.context.workspace_root)

    def _config_checksum(self) -> str:
        return _checksum_file(self.context.workspace_root / "qa-auto.yaml")

    def _failure_groups(self, run_id: str) -> tuple[tuple[_FailureGroup, ...], str]:
        try:
            loaded = self.web_runs.load_terminal_result(run_id)
        except WebRunExecutionError as exc:
            code: BugSubmissionErrorCode = (
                "RUN_NOT_FOUND" if exc.code == "RUN_NOT_FOUND" else "REPORT_INCOMPLETE"
            )
            raise PingCodeBugSubmissionError(
                code,
                exc.message,
                recovery=exc.recovery,
            ) from exc
        report_path = loaded.run_dir / "report.html"
        _checksum_file(report_path)
        plan = _read_json(loaded.run_dir / "run-plan.json")
        environment = plan.get("environment")
        if (
            plan.get("schema") != "qa-auto.run-plan/v2"
            or plan.get("run_id") != run_id
            or not isinstance(environment, str)
            or not environment
        ):
            raise PingCodeBugSubmissionError(
                "REPORT_INCOMPLETE",
                "the selected Web run plan is incomplete",
                recovery="rerun the exact local Web scope and regenerate its report",
            )
        try:
            cases = load_case_index(self.context)
        except CaseLifecycleError as exc:
            raise PingCodeBugSubmissionError(
                "REPORT_INCOMPLETE",
                "the local Case v2 index cannot explain the failed run",
                recovery="repair the approved Case v2 assets before preparing Bugs",
            ) from exc
        try:
            project_id = pingcode_local_config(self.context).project_id
        except ConfigV2Error as exc:
            raise PingCodeBugSubmissionError(
                "VALIDATION_FAILED",
                "the configured PingCode project is unavailable",
                recovery="repair the workspace PingCode configuration",
            ) from exc
        groups: list[_FailureGroup] = []
        for result in loaded.outcome.cases:
            if result.status not in {"failed", "error"}:
                continue
            indexed = cases.get(result.case_id)
            if indexed is None:
                raise PingCodeBugSubmissionError(
                    "REPORT_INCOMPLETE",
                    "a failed result no longer maps to a reviewed Case v2 asset",
                    recovery="restore the reviewed case or rerun the current approved scope",
                )
            case, _case_path = indexed
            messages = [
                step.message or step.error_code
                for step in result.steps
                if step.status in {"failed", "error"} and (step.message or step.error_code)
            ]
            summary = normalize_failure_summary(
                "; ".join(str(item) for item in messages)
                or f"automation finished with {result.status}"
            )
            fingerprint = "sha256:" + _digest(
                {
                    "version": 2,
                    "project_id": project_id,
                    "case_id": result.case_id,
                    "status": result.status,
                    "summary": summary,
                }
            )
            title = redact_text(case.title).strip()[:200] or "未命名测试用例"
            failure_status = cast(Literal["failed", "error"], result.status)
            status_label = "失败" if failure_status == "failed" else "执行错误"
            request_title = f"[QA Auto] {title} - {status_label}"[:255]
            preconditions = (
                "\n".join(f"- {redact_text(item)}" for item in case.preconditions)
                or "- 使用本次自动化测试环境的既有前置条件。"
            )
            data_requirements = (
                "\n".join(f"- {redact_text(item)}" for item in case.data_requirements)
                or "- 无额外测试数据要求。"
            )
            steps = "\n".join(
                f"{index}. {redact_text(item.action)}\n   期望: {redact_text(item.expected_result)}"
                for index, item in enumerate(case.steps, start=1)
            )
            failed_steps = [step for step in result.steps if step.status in {"failed", "error"}]
            actual_details = (
                "\n".join(
                    (
                        f"- 步骤 {redact_text(step.step_id)}: "
                        f"{redact_text(step.message or step.error_code or step.status)}"
                        + (f"; 页面: {redact_text(step.current_url)}" if step.current_url else "")
                    )
                    for step in failed_steps
                )
                or f"- {summary}"
            )
            screenshots: list[_ScreenshotEvidence] = []
            for step in failed_steps:
                for reference in step.evidence:
                    if Path(reference).suffix.casefold() != ".png":
                        continue
                    screenshots.append(
                        _screenshot_evidence(
                            self.context.workspace_root,
                            loaded.run_dir,
                            result.case_id,
                            step.step_id,
                            reference,
                        )
                    )
            if len(screenshots) > MAX_SCREENSHOTS_PER_FAILURE:
                raise PingCodeBugSubmissionError(
                    "REPORT_INCOMPLETE",
                    "a failed case contains too many screenshot attachments",
                    recovery="retain at most one bounded PNG for each failed step",
                )
            evidence_ref = f"qa-tests/runs/{run_id}/report.html"
            screenshot_summary = (
                f"本次提交包含 {len(screenshots)} 张失败截图; 每张都会上传为附件; "
                f"在 {MAX_INLINE_RICH_DESCRIPTION_CHARS:,} 字符预算内还会以单份 Base64 "
                "图片复制到本节显示; "
                "超出预算的截图仅保留在 Bug 顶部的“附件”区域。\n"
                + "\n".join(f"- {item.title}" for item in screenshots)
                if screenshots
                else "本次运行没有捕获到失败截图。"
            )
            browser_engine = redact_text(str(loaded.raw.get("browser_engine", "unknown")))
            execution_surface = redact_text(str(loaded.raw.get("execution_surface", "unknown")))
            started_at = redact_text(str(loaded.raw.get("started_at", "unknown")))
            finished_at = redact_text(str(loaded.raw.get("finished_at", "unknown")))
            description = redact_text(
                "QA Auto 自动化测试发现一个独立问题。\n\n"
                "【基本信息】\n"
                f"测试用例: {result.case_id} - {title}\n"
                f"测试环境: {environment}\n"
                f"执行方式: {execution_surface} / {browser_engine}\n"
                f"运行时间: {started_at} 至 {finished_at}\n"
                f"用例优先级: {case.priority}\n"
                f"用例风险: {case.risk}\n"
                f"测试结果: {status_label}\n\n"
                "【测试目标】\n"
                f"{case.objective}\n\n"
                "【前置条件】\n"
                f"{preconditions}\n\n"
                "【测试数据】\n"
                f"{data_requirements}\n\n"
                "【重现步骤】\n"
                f"{steps}\n\n"
                "【预期结果】\n"
                f"{case.expected_result}\n\n"
                "【实际结果】\n"
                f"{actual_details}\n\n"
                "【失败证据】\n"
                f"{screenshot_summary}\n\n"
                "【QA Auto 追踪】\n"
                f"本地报告: {evidence_ref}\n"
                f"失败指纹: {fingerprint}"
            )[:MAX_DESCRIPTION_CHARS]
            if (
                redact_text(request_title) != request_title
                or redact_text(description) != description
            ):
                raise PingCodeBugSubmissionError(
                    "SECRET_REDACTION_FAILED",
                    "a Bug draft is not stable after secret redaction",
                    recovery="remove secret-like values from the local case or run result",
                )
            idempotency_key = "v2:pingcode-bug:" + _digest(
                {"project_id": project_id, "fingerprint": fingerprint}
            )
            groups.append(
                _FailureGroup(
                    case_id=result.case_id,
                    case_title=title,
                    status=failure_status,
                    fingerprint=fingerprint,
                    summary=summary,
                    environment=environment,
                    case_priority=case.priority,
                    request_title=request_title,
                    request_description=description,
                    replay_steps=steps,
                    evidence_ref=evidence_ref,
                    screenshots=tuple(screenshots),
                    idempotency_key=idempotency_key,
                )
            )
        if not groups:
            raise PingCodeBugSubmissionError(
                "VALIDATION_FAILED",
                "the selected test run has no failed or error results",
                recovery="select a terminal run containing a failed or error case",
            )
        return tuple(groups), _checksum_file(loaded.raw_path)

    def _credentials(self) -> ClientCredentials:
        try:
            config = pingcode_local_config(self.context)
        except ConfigV2Error as exc:
            raise PingCodeBugSubmissionError(
                "VALIDATION_FAILED",
                "the PingCode Bug configuration is unavailable",
                recovery="repair the workspace PingCode configuration",
            ) from exc
        if not self.credential_store.available():
            raise PingCodeBugSubmissionError(
                "AUTH_REQUIRED",
                "the configured OS Keychain is unavailable",
                recovery="unlock or configure the OS Keychain and retry",
            )
        try:
            credentials = self.credential_store.load_credentials(config.credential_alias)
        except TokenStoreError as exc:
            raise PingCodeBugSubmissionError(
                "AUTH_REQUIRED",
                "the configured PingCode credential entry cannot be read safely",
                recovery="replace the configured Client Credentials in the OS Keychain",
            ) from exc
        if credentials is None:
            raise PingCodeBugSubmissionError(
                "AUTH_REQUIRED",
                "the configured PingCode credential alias has no stored credentials",
                recovery="store Client Credentials under the configured local alias",
            )
        return credentials

    def _gateway(self) -> PingCodeBugSubmissionGateway:
        try:
            config = pingcode_local_config(self.context)
            return self.gateway_factory(config.base_url)
        except (ConfigV2Error, TypeError, ValueError) as exc:
            raise PingCodeBugSubmissionError(
                "REMOTE_ERROR",
                "the configured PingCode endpoint cannot be used safely",
                recovery="configure a valid HTTPS PingCode API base URL",
            ) from exc

    async def _access_token(
        self,
        gateway: PingCodeBugSubmissionGateway,
    ) -> SecretStr:
        try:
            return (await gateway.issue_access_token(self._credentials())).access_token
        except TokenIssueError as exc:
            raise PingCodeBugSubmissionError(
                "AUTH_REQUIRED" if exc.invalid_credentials else "REMOTE_ERROR",
                "PingCode Client Credentials authentication failed"
                if exc.invalid_credentials
                else "the PingCode authentication service could not be verified",
                recovery="replace the configured Client Credentials and retry"
                if exc.invalid_credentials
                else "retry after the PingCode authentication service recovers",
            ) from exc

    async def _remote_duplicates(
        self,
        gateway: PingCodeBugSubmissionGateway,
        access_token: SecretStr,
        schema: PingCodeBugSchemaResultV2,
        group: _FailureGroup,
    ) -> tuple[dict[str, str], ...]:
        try:
            values = await gateway.search_work_items(
                access_token,
                schema.project_id,
                group.fingerprint,
            )
        except PingCodeError as exc:
            code = _mapped_remote_error(exc)
            raise PingCodeBugSubmissionError(
                code,
                "PingCode Bug duplicate search failed",
                recovery="verify the API permission and retry the read-only duplicate search",
            ) from exc
        except (TypeError, ValueError) as exc:
            raise PingCodeBugSubmissionError(
                "REMOTE_ERROR",
                "PingCode returned an invalid duplicate-search response",
                recovery="retry after verifying the PingCode work-item search contract",
            ) from exc
        matches = tuple(
            candidate
            for value in values[:MAX_REMOTE_CANDIDATES]
            if (
                candidate := _safe_remote_candidate(
                    value,
                    project_id=schema.project_id,
                    bug_type_id=schema.bug_type.id,
                    fingerprint=group.fingerprint,
                )
            )
            is not None
        )
        return matches

    async def _existing_work_item_description(
        self,
        gateway: PingCodeBugSubmissionGateway,
        access_token: SecretStr,
        work_item_id: str,
    ) -> str:
        try:
            response = await gateway.get_work_item(access_token, work_item_id)
        except PingCodeError as exc:
            raise PingCodeBugSubmissionError(
                _mapped_remote_error(exc),
                "the existing PingCode Bug could not be read before preview",
                recovery="verify the API permission and prepare a fresh read-only preview",
            ) from exc
        except (TypeError, ValueError) as exc:
            raise PingCodeBugSubmissionError(
                "REMOTE_ERROR",
                "PingCode returned an invalid existing Bug response",
                recovery="retry after verifying the PingCode work-item read contract",
            ) from exc
        description = response.get("description")
        if (
            response.get("id") != work_item_id
            or not isinstance(description, str)
            or len(description) > MAX_INLINE_RICH_DESCRIPTION_CHARS
        ):
            raise PingCodeBugSubmissionError(
                "REMOTE_ERROR",
                "PingCode returned an invalid existing Bug description",
                recovery="repair the existing Bug description before retrying evidence update",
            )
        return description

    async def _duplicate_analysis(
        self,
        groups: tuple[_FailureGroup, ...],
        schema: PingCodeBugSchemaResultV2,
    ) -> dict[str, dict[str, object]]:
        analysis: dict[str, dict[str, object]] = {}
        gateway = self._gateway()
        try:
            access_token = await self._access_token(gateway)
            for group in groups:
                local = self.database.get_idempotency(group.idempotency_key)
                local_state = str(local["status"]) if local is not None else None
                local_remote_id = (
                    str(local["response_ref"])
                    if local is not None and local.get("response_ref")
                    else None
                )
                existing_description: str | None = None
                target: dict[str, str] | None = None
                remote: tuple[dict[str, str], ...]
                if local_state in {"pending", "uncertain"}:
                    remote = ()
                    action = "skip"
                    reason = "此前创建结果尚不确定。需要先在 PingCode 中核对"
                else:
                    remote = await self._remote_duplicates(
                        gateway,
                        access_token,
                        schema,
                        group,
                    )
                    if local_state == "completed" and local_remote_id is not None:
                        matching_local = tuple(
                            remote_item
                            for remote_item in remote
                            if remote_item["id"] == local_remote_id
                        )
                        if len(matching_local) == 1:
                            target = matching_local[0]
                        else:
                            action = "skip"
                            reason = (
                                "本地幂等记录映射的 PingCode Bug 无法通过当前失败指纹唯一确认"
                            )
                    elif len(remote) == 1:
                        target = remote[0]
                    elif len(remote) > 1:
                        action = "skip"
                        reason = "PingCode 中存在多个相同失败指纹候选; 不能自动选择更新目标"
                    else:
                        action = "create"
                        reason = "未发现本地或远端重复 Bug"
                    if target is not None:
                        existing_description = await self._existing_work_item_description(
                            gateway,
                            access_token,
                            target["id"],
                        )
                        if not group.screenshots:
                            action = "skip"
                            reason = "已有 Bug 已匹配; 本次失败没有新的截图证据可补充"
                        elif self._description_has_current_screenshots(
                            existing_description,
                            group.screenshots,
                        ):
                            action = "skip"
                            reason = "已有 Bug 正文已包含本次全部失败截图; 无需重复更新"
                        else:
                            action = "update"
                            reason = "已有 Bug 需要补充本次失败截图附件和正文预览"
                analysis[group.case_id] = {
                    "action": action,
                    "reason": reason,
                    "local_status": local_state,
                    "local_remote_work_item_id": local_remote_id,
                    "remote_candidates": list(remote),
                    "target": target,
                    "existing_description": existing_description,
                }
        finally:
            await gateway.close()
        return analysis

    async def find_duplicates(
        self,
        run_id: str,
        *,
        window_days: int | None = None,
    ) -> dict[str, object]:
        if window_days is not None and not 1 <= window_days <= 365:
            raise PingCodeBugSubmissionError(
                "VALIDATION_FAILED",
                "the duplicate window must be between 1 and 365 days",
                recovery="select a bounded duplicate window",
            )
        groups, _raw_checksum = self._failure_groups(run_id)
        schema = await self.schema_provider.discover()
        analysis = await self._duplicate_analysis(groups, schema)
        candidates = []
        for group in groups:
            item = analysis[group.case_id]
            candidate: dict[str, object] = {
                "case_id": group.case_id,
                "case_title": group.case_title,
                "fingerprint": group.fingerprint,
                "action": item["action"],
                "reason": item["reason"],
                "local_status": item["local_status"],
                "local_remote_work_item_id": item["local_remote_work_item_id"],
                "remote_candidates": item["remote_candidates"],
            }
            target = item.get("target")
            existing_description = item.get("existing_description")
            if isinstance(target, Mapping) and isinstance(existing_description, str):
                candidate["update_target"] = {
                    "identifier": target.get("identifier"),
                    "title": target.get("title"),
                    "existing_description_sha256": hashlib.sha256(
                        existing_description.encode("utf-8")
                    ).hexdigest(),
                    "existing_description_chars": len(existing_description),
                }
            candidates.append(candidate)
        return {
            "run_id": run_id,
            "failure_groups": [group.public_dict() for group in groups],
            "candidates": candidates,
            "recommendations": [
                {
                    "case_id": item["case_id"],
                    "action": item["action"],
                    "reason": item["reason"],
                }
                for item in candidates
            ],
            "window_days": window_days or 30,
            "pingcode_writes": 0,
        }

    @staticmethod
    def _state_id(schema: PingCodeBugSchemaResultV2, requested: str | None) -> str:
        states = {item.id for item in schema.initial_states}
        if requested is not None:
            if requested not in states:
                raise PingCodeBugSubmissionError(
                    "BUG_SCHEMA_AMBIGUOUS",
                    "the selected state is not an initial state in the discovered Bug schema",
                    recovery="select one exact initial state from the current schema preview",
                )
            return requested
        if len(states) != 1:
            raise PingCodeBugSubmissionError(
                "BUG_SCHEMA_AMBIGUOUS",
                "PingCode exposes multiple initial Bug states",
                recovery="select one exact initial state before preparing the submission",
            )
        return next(iter(states))

    @staticmethod
    def _decisions(
        groups: tuple[_FailureGroup, ...],
        decisions: Mapping[str, str] | None,
    ) -> dict[str, BugDecision]:
        case_ids = {group.case_id for group in groups}
        selected: dict[str, BugDecision] = {}
        for case_id, value in (decisions or {}).items():
            if case_id not in case_ids or value not in {"create", "update", "skip"}:
                raise PingCodeBugSubmissionError(
                    "VALIDATION_FAILED",
                    (
                        "Bug decisions must reference current failed case IDs with create, "
                        "update, or skip"
                    ),
                    recovery="review the current failure candidates and prepare a fresh preview",
                )
            selected[case_id] = value  # type: ignore[assignment]
        return selected

    async def preview(
        self,
        run_id: str,
        *,
        state_id: str | None = None,
        decisions: Mapping[str, str] | None = None,
    ) -> dict[str, object]:
        groups, raw_checksum = self._failure_groups(run_id)
        schema = await self.schema_provider.discover()
        try:
            config = pingcode_local_config(self.context)
        except ConfigV2Error as exc:
            raise PingCodeBugSubmissionError(
                "VALIDATION_FAILED",
                "the PingCode Bug field configuration is unavailable",
                recovery="repair the workspace PingCode configuration",
            ) from exc
        selected_state = self._state_id(schema, state_id)
        selected_decisions = self._decisions(groups, decisions)
        analysis = await self._duplicate_analysis(groups, schema)
        creates: list[dict[str, object]] = []
        updates: list[_ExistingBugUpdatePreview] = []
        skips: list[dict[str, object]] = []
        for group in groups:
            duplicate = analysis[group.case_id]
            requested = selected_decisions.get(group.case_id)
            if requested == "skip":
                skips.append(
                    {
                        "case_id": group.case_id,
                        "case_title": group.case_title,
                        "fingerprint": group.fingerprint,
                        "reason": "测试人员选择跳过该候选",
                    }
                )
                continue
            recommended_action = duplicate["action"]
            if requested is not None and requested != recommended_action:
                raise PingCodeBugSubmissionError(
                    "VALIDATION_FAILED",
                    "a Bug decision cannot override the safe duplicate target classification",
                    recovery="use the recommended create/update action or explicitly skip it",
                )
            if recommended_action == "skip":
                skips.append(
                    {
                        "case_id": group.case_id,
                        "case_title": group.case_title,
                        "fingerprint": group.fingerprint,
                        "reason": duplicate["reason"],
                        "remote_candidates": duplicate["remote_candidates"],
                    }
                )
                continue
            if recommended_action == "update":
                target = duplicate.get("target")
                existing_description = duplicate.get("existing_description")
                if not isinstance(target, Mapping) or not isinstance(
                    existing_description,
                    str,
                ):
                    raise PingCodeBugSubmissionError(
                        "REMOTE_ERROR",
                        "the existing PingCode Bug update target is incomplete",
                        recovery="prepare a fresh duplicate preview",
                    )
                remote_id = target.get("id")
                if not isinstance(remote_id, str):
                    raise PingCodeBugSubmissionError(
                        "REMOTE_ERROR",
                        "the existing PingCode Bug update target is invalid",
                        recovery="prepare a fresh duplicate preview",
                    )
                remote_identifier = target.get("identifier")
                updates.append(
                    _ExistingBugUpdatePreview(
                        case_id=group.case_id,
                        case_title=group.case_title,
                        status=group.status,
                        fingerprint=group.fingerprint,
                        remote_work_item_id=remote_id,
                        remote_identifier=(
                            str(remote_identifier)
                            if isinstance(remote_identifier, str)
                            else None
                        ),
                        remote_title=str(target.get("title") or "PingCode Bug"),
                        existing_description=existing_description,
                        existing_description_sha256=hashlib.sha256(
                            existing_description.encode("utf-8")
                        ).hexdigest(),
                        existing_description_chars=len(existing_description),
                        evidence_ref=group.evidence_ref,
                        screenshots=tuple(
                            item.public_dict() for item in group.screenshots
                        ),
                    )
                )
                continue
            extra_fields, field_resolution = _submission_fields(group, schema, config)
            request: dict[str, object] = {
                "project_id": schema.project_id,
                "type_id": schema.bug_type.id,
                "title": group.request_title,
                "description": group.request_description,
                "state_id": selected_state,
            }
            request.update(extra_fields)
            creates.append(
                {
                    "case_id": group.case_id,
                    "case_title": group.case_title,
                    "status": group.status,
                    "fingerprint": group.fingerprint,
                    "summary": group.summary,
                    "request": request,
                    "field_resolution": field_resolution,
                    "idempotency_key": group.idempotency_key,
                    "evidence_ref": group.evidence_ref,
                    "screenshots": [item.public_dict() for item in group.screenshots],
                }
            )
        evidence_refs = tuple(
            dict.fromkeys(
                reference
                for group in groups
                for reference in (
                    group.evidence_ref,
                    *(item.ref for item in group.screenshots),
                )
            )
        )
        config_checksum = self._config_checksum()
        scope = {
            "operation": "submit_pingcode_bug_evidence_from_web_run_v2",
            "workspace_root": self._workspace_key,
            "run_id": run_id,
            "raw_checksum": raw_checksum,
            "config_checksum": config_checksum,
            "project_id": schema.project_id,
            "bug_type_id": schema.bug_type.id,
            "state_id": selected_state,
            "creates": creates,
            "updates": [item.scope_dict() for item in updates],
            "skips": skips,
            "evidence_refs": evidence_refs,
        }
        digest = _digest(scope)
        preview = _SubmissionPreview(
            preview_id=f"pingcode-bug-submit-{digest}",
            scope_digest=f"sha256:{digest}",
            run_id=run_id,
            project_id=schema.project_id,
            creates=tuple(creates),
            updates=tuple(updates),
            skips=tuple(skips),
            evidence_refs=evidence_refs,
            raw_checksum=raw_checksum,
            config_checksum=config_checksum,
            expires_at=self.clock().astimezone(UTC) + PREVIEW_LIFETIME,
        )
        key = (self._workspace_key, preview.preview_id)
        _PREVIEWS[key] = preview
        _PREVIEWS.move_to_end(key)
        while len(_PREVIEWS) > MAX_PREVIEWS:
            _PREVIEWS.popitem(last=False)
        create_screenshot_count = sum(
            len(screenshots)
            for candidate in preview.creates
            if isinstance((screenshots := candidate.get("screenshots")), list)
        )
        update_screenshot_count = sum(len(candidate.screenshots) for candidate in preview.updates)
        screenshot_count = create_screenshot_count + update_screenshot_count
        requires_write = bool(preview.creates or preview.updates)
        authorization_request = {
            "required": requires_write,
            "destination_system": "PingCode",
            "destination_project_id": preview.project_id,
            "bug_count": len(preview.creates),
            "existing_bug_update_count": len(preview.updates),
            "work_item_count": len(preview.creates) + len(preview.updates),
            "screenshot_count": screenshot_count,
            "data_categories": (
                [
                    "configured test target URL and Origin",
                    "internal test case steps, expected results, and observed failures",
                    (
                        "failure screenshot bytes uploaded as attachments and possibly copied "
                        "as Base64 image data in the Bug description; they may contain names, "
                        "email addresses, entered values, or page content"
                    ),
                ]
                if requires_write
                else []
            ),
            "screenshot_delivery": {
                "attachment_upload": bool(screenshot_count),
                "description_base64_copy": bool(screenshot_count),
                "inline_budget_chars": MAX_INLINE_RICH_DESCRIPTION_CHARS,
                "overflow_behavior": "partial_inline_or_attachment_only",
            },
            "required_user_action": (
                "explicitly authorize creating new Bugs and/or updating the displayed existing "
                "Bugs with this exact evidence batch in the listed PingCode project before "
                "create_pingcode_bugs_from_run"
                if requires_write
                else "none"
            ),
        }
        return {
            "preview_id": preview.preview_id,
            "scope_digest": preview.scope_digest,
            "project_id": preview.project_id,
            "creates": list(preview.creates),
            "updates": [item.public_dict() for item in preview.updates],
            "skips": list(preview.skips),
            "evidence_refs": list(preview.evidence_refs),
            "schema_confidence": schema.confidence,
            "requires_confirmation": requires_write,
            "authorization_request": authorization_request,
            "pingcode_writes": 0,
        }

    def _verify_preview(
        self,
        *,
        preview_id: str,
        scope_digest: str,
        confirmed: bool,
    ) -> _SubmissionPreview:
        if not confirmed:
            raise PingCodeBugSubmissionError(
                "AUTHORIZATION_REQUIRED",
                "the exact PingCode Bug creation scope was not authorized",
                recovery=(
                    "obtain the tester's explicit informed approval for the exact displayed Bug "
                    "and screenshot batch and listed PingCode project, then retry without rerunning"
                ),
            )
        key = (self._workspace_key, preview_id)
        preview = _PREVIEWS.get(key)
        if (
            preview is None
            or preview.scope_digest != scope_digest
            or self.clock().astimezone(UTC) > preview.expires_at
        ):
            raise PingCodeBugSubmissionError(
                "SCOPE_MISMATCH",
                "the PingCode Bug preview is missing, changed, or expired",
                recovery="generate and review a fresh Bug submission preview",
            )
        try:
            groups, raw_checksum = self._failure_groups(preview.run_id)
        except PingCodeBugSubmissionError as exc:
            raise PingCodeBugSubmissionError(
                "SCOPE_MISMATCH",
                "the immutable failed run or its evidence changed after Bug preview",
                recovery="generate and review a fresh Bug submission preview",
            ) from exc
        if not groups or raw_checksum != preview.raw_checksum:
            raise PingCodeBugSubmissionError(
                "SCOPE_MISMATCH",
                "the immutable failed run changed after Bug preview",
                recovery="generate and review a fresh Bug submission preview",
            )
        groups_by_case = {group.case_id: group for group in groups}
        for candidate in preview.creates:
            case_id = candidate.get("case_id")
            group = groups_by_case.get(str(case_id))
            expected = candidate.get("screenshots")
            current = (
                [item.public_dict() for item in group.screenshots] if group is not None else None
            )
            if expected != current:
                raise PingCodeBugSubmissionError(
                    "SCOPE_MISMATCH",
                    "a failure screenshot changed after the PingCode Bug preview",
                    recovery="generate and review a fresh Bug submission preview",
                )
        for update_candidate in preview.updates:
            group = groups_by_case.get(update_candidate.case_id)
            current = (
                [item.public_dict() for item in group.screenshots]
                if group is not None
                else None
            )
            if list(update_candidate.screenshots) != current:
                raise PingCodeBugSubmissionError(
                    "SCOPE_MISMATCH",
                    "a failure screenshot changed after the existing Bug update preview",
                    recovery="generate and review a fresh Bug submission preview",
                )
        if self._config_checksum() != preview.config_checksum:
            raise PingCodeBugSubmissionError(
                "SCOPE_MISMATCH",
                "the configured PingCode project changed after Bug preview",
                recovery="generate and review a fresh Bug submission preview",
            )
        return preview

    @staticmethod
    def _created_reference(
        response: dict[str, Any],
        *,
        project_id: str,
    ) -> tuple[str, str | None]:
        remote_id = response.get("id")
        if not isinstance(remote_id, str) or PINGCODE_RESOURCE_ID.fullmatch(remote_id) is None:
            raise ValueError("PingCode returned an invalid created work-item ID")
        project = response.get("project")
        if isinstance(project, Mapping) and project.get("id") != project_id:
            raise ValueError("created work item escaped the configured project allowlist")
        identifier = response.get("identifier")
        return remote_id, redact_text(identifier)[:128] if isinstance(identifier, str) else None

    @staticmethod
    def _created_attachment_reference(
        response: dict[str, Any],
        *,
        expected_size: int,
    ) -> tuple[str, str]:
        remote_id = response.get("id")
        title = response.get("title")
        download_url = response.get("download_url")
        url_parts = urlsplit(download_url) if isinstance(download_url, str) else None
        if (
            not isinstance(remote_id, str)
            or PINGCODE_RESOURCE_ID.fullmatch(remote_id) is None
            or not isinstance(title, str)
            or not isinstance(download_url, str)
            or not download_url
            or len(download_url) > MAX_ATTACHMENT_DOWNLOAD_URL_CHARS
            or url_parts is None
            or url_parts.scheme != "https"
            or url_parts.hostname is None
            or url_parts.username is not None
            or url_parts.password is not None
            or url_parts.fragment
            or any(
                character.isspace() or character in "()<>"
                for character in download_url
            )
            or response.get("type") != "file"
            or response.get("file_type") != "image"
            or response.get("ext") != "png"
            or response.get("size") != expected_size
        ):
            raise ValueError("PingCode returned an invalid screenshot attachment response")
        return remote_id, redact_text(title)[:255]

    @staticmethod
    def _updated_description_reference(response: dict[str, Any]) -> None:
        if (
            response.get("inserts") != 0
            or response.get("updates") != 1
            or response.get("deletes") != 0
        ):
            raise ValueError("PingCode returned an invalid description update response")

    @staticmethod
    def _description_with_inline_screenshots(
        description: str,
        screenshots: list[tuple[str, bytes]],
    ) -> _ValidatedInlineRichDescription:
        if (
            not description
            or len(description) > MAX_DESCRIPTION_CHARS
            or not screenshots
        ):
            raise ValueError("the source Bug description is invalid")
        rendered: list[str] = []
        for raw_block in description.split("\n\n"):
            lines = [line for line in raw_block.splitlines() if line]
            if lines:
                rendered.append(
                    "<p>" + "<br>".join(html.escape(line) for line in lines) + "</p>"
                )
        prefix = "".join(rendered)
        heading = f"<p><strong>{_MANAGED_PREVIEW_HEADING}</strong></p>"
        image_blocks: list[tuple[str, str]] = []
        for title, content in screenshots:
            if (
                not isinstance(content, bytes)
                or not content.startswith(b"\x89PNG\r\n\x1a\n")
                or len(content) > MAX_SCREENSHOT_BYTES
            ):
                raise ValueError("an inline screenshot is not a validated PNG")
            encoded = base64.b64encode(content).decode("ascii")
            source = PNG_DATA_URL_PREFIX + encoded
            alt = re.sub(r"[\r\n]+", " ", title)
            image_blocks.append(
                (
                    f'<p><img src="{source}" '
                    f'alt="{html.escape(alt, quote=True)}" /></p>',
                    hashlib.sha256(content).hexdigest(),
                )
            )

        included = list(image_blocks)
        while included and len(prefix) + len(heading) + sum(
            len(block) for block, _ in included
        ) > MAX_INLINE_RICH_DESCRIPTION_CHARS:
            included.pop()
        attachment_only_count = len(image_blocks) - len(included)
        fallback = (
            f"<p>{INLINE_ATTACHMENT_FALLBACK_TEXT}</p>"
            if attachment_only_count
            else ""
        )
        while included and len(prefix) + len(heading) + sum(
            len(block) for block, _ in included
        ) + len(fallback) > MAX_INLINE_RICH_DESCRIPTION_CHARS:
            included.pop()
            attachment_only_count += 1
        managed_suffix = heading + "".join(block for block, _ in included) + fallback
        rich_description = prefix + managed_suffix
        if len(rich_description) > MAX_INLINE_RICH_DESCRIPTION_CHARS:
            raise ValueError("the generated rich description exceeds the PingCode limit")
        inline_count = len(included)
        state: Literal["embedded", "partial_inline", "attachment_only"]
        if inline_count == 0:
            state = "attachment_only"
        elif attachment_only_count:
            state = "partial_inline"
        else:
            state = "embedded"
        return _ValidatedInlineRichDescription(
            value=rich_description,
            managed_suffix=managed_suffix,
            inline_checksums=tuple(checksum for _block, checksum in included),
            inline_count=inline_count,
            attachment_only_count=attachment_only_count,
            state=state,
            _trust_marker=_RICH_DESCRIPTION_TRUST_MARKER,
        )

    @staticmethod
    def _without_managed_failure_preview(description: str) -> str:
        value = _MANAGED_HTML_IMAGE_BLOCK.sub("", description)
        value = _MANAGED_MARKDOWN_IMAGE.sub("", value)
        value = _MANAGED_PREVIEW_HEADING_BLOCK.sub("", value)
        value = _MANAGED_FALLBACK_BLOCK.sub("", value)
        return value

    @staticmethod
    def _description_has_current_screenshots(
        description: str,
        screenshots: tuple[_ScreenshotEvidence, ...],
    ) -> bool:
        if not screenshots or _MANAGED_MARKDOWN_IMAGE.search(description):
            return False
        parser = _RichTextImageParser()
        parser.feed(description)
        parser.close()
        present = [
            checksum
            for source in parser.sources
            if (checksum := _png_data_url_checksum(source)) is not None
        ]
        expected = Counter(
            item.checksum.removeprefix("sha256:") for item in screenshots
        )
        actual = Counter(present)
        return all(actual[checksum] == count for checksum, count in expected.items())

    @staticmethod
    def _existing_description_with_inline_screenshots(
        description: str,
        screenshots: list[tuple[str, bytes]],
    ) -> _ValidatedInlineRichDescription:
        if (
            not isinstance(description, str)
            or len(description) > MAX_INLINE_RICH_DESCRIPTION_CHARS
            or not screenshots
        ):
            raise ValueError("the existing Bug description is invalid")
        prefix = PingCodeBugSubmissionServiceV2._without_managed_failure_preview(
            description
        )
        heading = f"<p><strong>{_MANAGED_PREVIEW_HEADING}</strong></p>"
        image_blocks: list[tuple[str, str]] = []
        for title, content in screenshots:
            if (
                not isinstance(content, bytes)
                or not content.startswith(b"\x89PNG\r\n\x1a\n")
                or len(content) > MAX_SCREENSHOT_BYTES
            ):
                raise ValueError("an inline screenshot is not a validated PNG")
            encoded = base64.b64encode(content).decode("ascii")
            alt = re.sub(r"[\r\n]+", " ", title)
            image_blocks.append(
                (
                    f'<p><img src="{PNG_DATA_URL_PREFIX}{encoded}" '
                    f'alt="{html.escape(alt, quote=True)}" /></p>',
                    hashlib.sha256(content).hexdigest(),
                )
            )

        included = list(image_blocks)
        while included and len(prefix) + len(heading) + sum(
            len(block) for block, _ in included
        ) > MAX_INLINE_RICH_DESCRIPTION_CHARS:
            included.pop()
        attachment_only_count = len(image_blocks) - len(included)
        fallback = (
            f"<p>{INLINE_ATTACHMENT_FALLBACK_TEXT}</p>"
            if attachment_only_count
            else ""
        )
        while included and len(prefix) + len(heading) + sum(
            len(block) for block, _ in included
        ) + len(fallback) > MAX_INLINE_RICH_DESCRIPTION_CHARS:
            included.pop()
            attachment_only_count += 1
        managed_suffix = heading + "".join(block for block, _ in included) + fallback
        if len(prefix) + len(managed_suffix) > MAX_INLINE_RICH_DESCRIPTION_CHARS:
            managed_suffix = ""
        rich_description = prefix + managed_suffix
        inline_count = len(included) if managed_suffix else 0
        attachment_only_count = len(image_blocks) - inline_count
        state: Literal["embedded", "partial_inline", "attachment_only"]
        if inline_count == 0:
            state = "attachment_only"
        elif attachment_only_count:
            state = "partial_inline"
        else:
            state = "embedded"
        return _ValidatedInlineRichDescription(
            value=rich_description,
            managed_suffix=managed_suffix,
            inline_checksums=tuple(
                checksum for _block, checksum in included[:inline_count]
            ),
            inline_count=inline_count,
            attachment_only_count=attachment_only_count,
            state=state,
            _trust_marker=_RICH_DESCRIPTION_TRUST_MARKER,
        )

    @staticmethod
    def _description_preserves_inline_screenshots(
        response: Mapping[str, object],
        expected: _ValidatedInlineRichDescription,
    ) -> bool:
        description = response.get("description")
        if not isinstance(description, str) or description != expected.value:
            return False
        parser = _RichTextImageParser()
        parser.feed(expected.managed_suffix)
        parser.close()
        if parser.has_origin_url or len(parser.sources) != expected.inline_count:
            return False
        if tuple(
            _png_data_url_checksum(source) for source in parser.sources
        ) != expected.inline_checksums:
            return False
        return not expected.attachment_only_count or (
            INLINE_ATTACHMENT_FALLBACK_TEXT in description
        )

    async def _apply_existing_bug_update(
        self,
        *,
        gateway: PingCodeBugSubmissionGateway,
        access_token: SecretStr,
        preview: _SubmissionPreview,
        candidate: _ExistingBugUpdatePreview,
        prepared_screenshots: tuple[tuple[Mapping[str, object], bytes], ...],
    ) -> tuple[dict[str, object], list[dict[str, object]], int, int]:
        current_description = await self._existing_work_item_description(
            gateway,
            access_token,
            candidate.remote_work_item_id,
        )
        item: dict[str, object] = {
            "case_id": candidate.case_id,
            "case_title": candidate.case_title,
            "fingerprint": candidate.fingerprint,
            "remote_work_item_id": candidate.remote_work_item_id,
            "remote_identifier": candidate.remote_identifier,
            "attachments": [],
            "description_state": "not_applicable",
            "inline_screenshot_count": 0,
            "attachment_only_screenshot_count": 0,
            "write_count": 0,
        }
        recovery_required: list[dict[str, object]] = []
        if hashlib.sha256(current_description.encode("utf-8")).hexdigest() != (
            candidate.existing_description_sha256
        ):
            item["evidence_update_state"] = "scope_changed"
            recovery_required.append(
                {
                    "case_id": candidate.case_id,
                    "case_title": candidate.case_title,
                    "remote_work_item_id": candidate.remote_work_item_id,
                    "reason": (
                        "已有 Bug 正文在审批后发生变化; 为保护手工内容; 本次未上传或回写"
                    ),
                }
            )
            return item, recovery_required, 0, 0

        attached: list[dict[str, object]] = []
        inline_screenshots: list[tuple[str, bytes]] = []
        inline_attachment_ids: list[str] = []
        attachment_writes = 0
        description_writes = 0
        for raw_screenshot, content in prepared_screenshots:
            title = raw_screenshot.get("title")
            checksum = raw_screenshot.get("checksum")
            size = raw_screenshot.get("size")
            if (
                not isinstance(title, str)
                or not isinstance(checksum, str)
                or type(size) is not int
            ):
                raise PingCodeBugSubmissionError(
                    "SCOPE_MISMATCH",
                    "the confirmed existing-Bug screenshot metadata is invalid",
                    recovery="prepare a fresh Bug submission preview",
                )
            attachment_payload = {
                "principal_type": "work_item",
                "principal_id": candidate.remote_work_item_id,
                "title": title,
                "checksum": checksum,
                "size": size,
                "mime_type": "image/png",
            }
            attachment_key = "v2:pingcode-attachment:" + _digest(
                {"project_id": preview.project_id, **attachment_payload}
            )
            try:
                reserved = self.database.reserve_idempotency(
                    attachment_key,
                    "upload_pingcode_failure_screenshot_v2",
                    attachment_payload,
                )
            except ValueError as exc:
                raise PingCodeBugSubmissionError(
                    "SCOPE_MISMATCH",
                    "an existing-Bug screenshot key is bound to different evidence",
                    recovery="inspect the prior attachment and prepare a fresh run",
                ) from exc
            if not reserved:
                record = self.database.get_idempotency(attachment_key)
                attachment_id = record.get("response_ref") if record is not None else None
                if (
                    record is not None
                    and record.get("status") == "completed"
                    and isinstance(attachment_id, str)
                    and PINGCODE_RESOURCE_ID.fullmatch(attachment_id) is not None
                ):
                    attached.append(
                        {
                            "title": title,
                            "checksum": checksum,
                            "remote_attachment_id": attachment_id,
                            "state": "already_attached",
                        }
                    )
                    inline_screenshots.append((title, content))
                    inline_attachment_ids.append(attachment_id)
                else:
                    recovery_required.append(
                        {
                            "case_id": candidate.case_id,
                            "case_title": candidate.case_title,
                            "remote_work_item_id": candidate.remote_work_item_id,
                            "screenshot": {
                                "title": title,
                                "checksum": checksum,
                                "ref": raw_screenshot.get("ref"),
                            },
                            "reason": "此前截图上传结果尚不确定; 禁止盲目重试",
                        }
                    )
                continue
            try:
                response = await gateway.upload_work_item_attachment(
                    access_token,
                    candidate.remote_work_item_id,
                    title=title,
                    content=content,
                    mime_type="image/png",
                )
                attachment_id, attachment_title = self._created_attachment_reference(
                    response,
                    expected_size=size,
                )
            except PingCodeError as exc:
                self.database.fail_idempotency(
                    attachment_key,
                    status="uncertain" if exc.status_code >= 500 else "failed",
                )
                self.database.audit(
                    trace_id=preview.preview_id,
                    actor="enterprise_application",
                    action="upload_pingcode_failure_screenshot_v2",
                    resource=candidate.case_id,
                    outcome="recovery_required",
                )
                recovery_required.append(
                    {
                        "case_id": candidate.case_id,
                        "case_title": candidate.case_title,
                        "remote_work_item_id": candidate.remote_work_item_id,
                        "screenshot": {
                            "title": title,
                            "checksum": checksum,
                            "ref": raw_screenshot.get("ref"),
                        },
                        "reason": "已有 Bug 的截图附件未完成; 本地证据仍保留",
                        "error": _mapped_remote_error(exc),
                    }
                )
                continue
            except (TypeError, ValueError):
                self.database.fail_idempotency(attachment_key, status="uncertain")
                recovery_required.append(
                    {
                        "case_id": candidate.case_id,
                        "case_title": candidate.case_title,
                        "remote_work_item_id": candidate.remote_work_item_id,
                        "screenshot": {
                            "title": title,
                            "checksum": checksum,
                            "ref": raw_screenshot.get("ref"),
                        },
                        "reason": "PingCode 返回无法确认的已有 Bug 截图附件结果",
                    }
                )
                continue
            self.database.complete_idempotency(attachment_key, attachment_id)
            self.database.audit(
                trace_id=preview.preview_id,
                actor="enterprise_application",
                action="upload_pingcode_failure_screenshot_v2",
                resource=candidate.case_id,
                outcome="attached_to_existing_bug",
            )
            attachment_writes += 1
            inline_screenshots.append((attachment_title, content))
            inline_attachment_ids.append(attachment_id)
            attached.append(
                {
                    "title": attachment_title,
                    "checksum": checksum,
                    "remote_attachment_id": attachment_id,
                    "state": "attached",
                }
            )

        item["attachments"] = attached
        if not inline_screenshots:
            item["evidence_update_state"] = (
                "recovery_required" if recovery_required else "unchanged"
            )
            return item, recovery_required, attachment_writes, description_writes

        rich_description = self._existing_description_with_inline_screenshots(
            candidate.existing_description,
            inline_screenshots,
        )
        item["description_state"] = rich_description.state
        item["inline_screenshot_count"] = rich_description.inline_count
        item["attachment_only_screenshot_count"] = (
            rich_description.attachment_only_count
        )
        if not rich_description.managed_suffix:
            item["evidence_update_state"] = "attachment_only"
            item["write_count"] = attachment_writes
            return item, recovery_required, attachment_writes, description_writes

        description_payload = {
            "project_id": preview.project_id,
            "work_item_id": candidate.remote_work_item_id,
            "attachment_ids": list(inline_attachment_ids),
            "base_description_sha256": candidate.existing_description_sha256,
            "description_sha256": hashlib.sha256(
                rich_description.value.encode("utf-8")
            ).hexdigest(),
            "inline_count": rich_description.inline_count,
            "attachment_only_count": rich_description.attachment_only_count,
        }
        description_key = "v2:pingcode-inline-screenshots:" + _digest(
            description_payload
        )
        try:
            reserved_description = self.database.reserve_idempotency(
                description_key,
                "embed_pingcode_failure_screenshots_v2",
                description_payload,
            )
        except ValueError as exc:
            raise PingCodeBugSubmissionError(
                "SCOPE_MISMATCH",
                "an existing-Bug rich-description key is bound to different evidence",
                recovery="inspect the prior Bug and prepare a fresh submission",
            ) from exc
        if not reserved_description:
            record = self.database.get_idempotency(description_key)
            if record is not None and record.get("status") == "completed":
                item["description_state"] = "already_" + rich_description.state
                item["evidence_update_state"] = "already_updated"
            else:
                item["description_state"] = "recovery_required"
                item["evidence_update_state"] = "recovery_required"
                recovery_required.append(
                    {
                        "case_id": candidate.case_id,
                        "case_title": candidate.case_title,
                        "remote_work_item_id": candidate.remote_work_item_id,
                        "attachment_ids": list(inline_attachment_ids),
                        "reason": "此前已有 Bug 正文回写结果尚不确定; 禁止盲目重试",
                    }
                )
            item["write_count"] = attachment_writes
            return item, recovery_required, attachment_writes, description_writes

        try:
            response = await gateway.update_work_item_description(
                access_token,
                candidate.remote_work_item_id,
                rich_description,
            )
            self._updated_description_reference(response)
            description_writes += 1
            read_response = await gateway.get_work_item(
                access_token,
                candidate.remote_work_item_id,
            )
            if not self._description_preserves_inline_screenshots(
                read_response,
                rich_description,
            ):
                raise ValueError("PingCode did not preserve the existing Bug evidence update")
        except PingCodeError as exc:
            self.database.fail_idempotency(
                description_key,
                status="uncertain" if exc.status_code >= 500 else "failed",
            )
            item["description_state"] = "recovery_required"
            item["evidence_update_state"] = "recovery_required"
            recovery_required.append(
                {
                    "case_id": candidate.case_id,
                    "case_title": candidate.case_title,
                    "remote_work_item_id": candidate.remote_work_item_id,
                    "attachment_ids": list(inline_attachment_ids),
                    "reason": "已有 Bug 正文图片回写未完成; 附件已保留",
                    "error": _mapped_remote_error(exc),
                }
            )
        except (TypeError, ValueError):
            self.database.fail_idempotency(description_key, status="uncertain")
            item["description_state"] = "recovery_required"
            item["evidence_update_state"] = "recovery_required"
            recovery_required.append(
                {
                    "case_id": candidate.case_id,
                    "case_title": candidate.case_title,
                    "remote_work_item_id": candidate.remote_work_item_id,
                    "attachment_ids": list(inline_attachment_ids),
                    "reason": "PingCode 返回无法确认的已有 Bug 正文回写结果; 附件已保留",
                }
            )
        else:
            self.database.complete_idempotency(
                description_key,
                candidate.remote_work_item_id,
            )
            self.database.audit(
                trace_id=preview.preview_id,
                actor="enterprise_application",
                action="embed_pingcode_failure_screenshots_v2",
                resource=candidate.case_id,
                outcome="updated_existing_" + rich_description.state,
            )
            item["evidence_update_state"] = "updated"
        item["write_count"] = attachment_writes + description_writes
        return item, recovery_required, attachment_writes, description_writes

    async def create(
        self,
        *,
        preview_id: str,
        scope_digest: str,
        confirmed: bool,
    ) -> dict[str, object]:
        key = (self._workspace_key, preview_id)
        prior = _RESULTS.get(key)
        if prior is not None:
            return dict(prior)
        preview = self._verify_preview(
            preview_id=preview_id,
            scope_digest=scope_digest,
            confirmed=confirmed,
        )
        prepared_screenshots: dict[
            str,
            tuple[tuple[Mapping[str, object], bytes], ...],
        ] = {}
        screenshot_candidates: list[tuple[str, object]] = [
            (str(candidate["case_id"]), candidate.get("screenshots", []))
            for candidate in preview.creates
        ] + [
            (candidate.case_id, list(candidate.screenshots))
            for candidate in preview.updates
        ]
        for case_id, screenshots in screenshot_candidates:
            if not isinstance(screenshots, list):
                raise PingCodeBugSubmissionError(
                    "SCOPE_MISMATCH",
                    "the confirmed screenshot scope is invalid",
                    recovery="prepare a fresh Bug submission preview",
                )
            prepared: list[tuple[Mapping[str, object], bytes]] = []
            for raw_screenshot in screenshots:
                if not isinstance(raw_screenshot, Mapping):
                    raise PingCodeBugSubmissionError(
                        "SCOPE_MISMATCH",
                        "the confirmed screenshot scope is invalid",
                        recovery="prepare a fresh Bug submission preview",
                    )
                prepared.append(
                    (
                        raw_screenshot,
                        _read_screenshot_bytes(
                            self.context.workspace_root,
                            raw_screenshot,
                        ),
                    )
                )
            prepared_screenshots[case_id] = tuple(prepared)
        created: list[dict[str, object]] = []
        updated: list[dict[str, object]] = []
        skipped: list[dict[str, object]] = list(preview.skips)
        recovery_required: list[dict[str, object]] = []
        attachment_writes = 0
        description_writes = 0
        if preview.creates or preview.updates:
            gateway = self._gateway()
            try:
                access_token = await self._access_token(gateway)
                for candidate in preview.creates:
                    request = candidate["request"]
                    assert isinstance(request, dict)
                    fingerprint = str(candidate["fingerprint"])
                    case_id = str(candidate["case_id"])
                    remote = await gateway.search_work_items(
                        access_token,
                        preview.project_id,
                        fingerprint,
                    )
                    exact_remote = tuple(
                        item
                        for value in remote[:MAX_REMOTE_CANDIDATES]
                        if (
                            item := _safe_remote_candidate(
                                value,
                                project_id=preview.project_id,
                                bug_type_id=str(request["type_id"]),
                                fingerprint=fingerprint,
                            )
                        )
                        is not None
                    )
                    if exact_remote:
                        skipped.append(
                            {
                                "case_id": case_id,
                                "case_title": candidate["case_title"],
                                "fingerprint": fingerprint,
                                "reason": "创建前复核发现 PingCode 中已存在相同失败指纹",
                                "remote_candidates": list(exact_remote),
                            }
                        )
                        continue
                    idempotency_key = str(candidate["idempotency_key"])
                    try:
                        reserved = self.database.reserve_idempotency(
                            idempotency_key,
                            "create_pingcode_bug_v2",
                            request,
                        )
                    except ValueError as exc:
                        raise PingCodeBugSubmissionError(
                            "SCOPE_MISMATCH",
                            "a Bug idempotency key is bound to a different request",
                            recovery="inspect the prior mapping and prepare a fresh run",
                        ) from exc
                    if not reserved:
                        record = self.database.get_idempotency(idempotency_key)
                        if record is not None and record.get("status") == "completed":
                            skipped.append(
                                {
                                    "case_id": case_id,
                                    "case_title": candidate["case_title"],
                                    "fingerprint": fingerprint,
                                    "reason": "该失败指纹已由本机幂等记录映射到 PingCode Bug",
                                    "remote_work_item_id": record.get("response_ref"),
                                }
                            )
                        else:
                            recovery_required.append(
                                {
                                    "case_id": case_id,
                                    "case_title": candidate["case_title"],
                                    "fingerprint": fingerprint,
                                    "reason": "此前创建结果尚不确定。请先在 PingCode 中核对",
                                }
                            )
                        continue
                    try:
                        response = await gateway.create_work_item(access_token, request)
                        remote_id, remote_identifier = self._created_reference(
                            response,
                            project_id=preview.project_id,
                        )
                    except PingCodeError as exc:
                        code = _mapped_remote_error(exc)
                        if exc.status_code >= 500:
                            self.database.fail_idempotency(idempotency_key, status="uncertain")
                            self.database.audit(
                                trace_id=preview.preview_id,
                                actor="enterprise_application",
                                action="create_pingcode_bug_v2",
                                resource=case_id,
                                outcome="recovery_required",
                            )
                            recovery_required.append(
                                {
                                    "case_id": case_id,
                                    "case_title": candidate["case_title"],
                                    "fingerprint": fingerprint,
                                    "reason": "PingCode 写入结果不确定。禁止自动重试",
                                }
                            )
                            continue
                        self.database.fail_idempotency(idempotency_key, status="failed")
                        self.database.audit(
                            trace_id=preview.preview_id,
                            actor="enterprise_application",
                            action="create_pingcode_bug_v2",
                            resource=case_id,
                            outcome=code.casefold(),
                        )
                        raise PingCodeBugSubmissionError(
                            code,
                            "PingCode rejected the confirmed Bug create request",
                            recovery=(
                                "repair the API permission or Bug field contract and re-preview"
                            ),
                        ) from exc
                    except (TypeError, ValueError):
                        self.database.fail_idempotency(idempotency_key, status="uncertain")
                        self.database.audit(
                            trace_id=preview.preview_id,
                            actor="enterprise_application",
                            action="create_pingcode_bug_v2",
                            resource=case_id,
                            outcome="recovery_required",
                        )
                        recovery_required.append(
                            {
                                "case_id": case_id,
                                "case_title": candidate["case_title"],
                                "fingerprint": fingerprint,
                                "reason": "PingCode 返回无法确认的创建结果。禁止自动重试",
                            }
                        )
                        continue
                    self.database.complete_idempotency(idempotency_key, remote_id)
                    self.database.audit(
                        trace_id=preview.preview_id,
                        actor="enterprise_application",
                        action="create_pingcode_bug_v2",
                        resource=case_id,
                        outcome="created",
                    )
                    created_item: dict[str, object] = {
                        "case_id": case_id,
                        "case_title": candidate["case_title"],
                        "fingerprint": fingerprint,
                        "remote_work_item_id": remote_id,
                        "remote_identifier": remote_identifier,
                        "attachments": [],
                    }
                    attached: list[dict[str, object]] = []
                    inline_screenshots: list[tuple[str, bytes]] = []
                    inline_attachment_ids: list[str] = []
                    for raw_screenshot, content in prepared_screenshots[case_id]:
                        title = raw_screenshot.get("title")
                        checksum = raw_screenshot.get("checksum")
                        size = raw_screenshot.get("size")
                        if (
                            not isinstance(title, str)
                            or not isinstance(checksum, str)
                            or type(size) is not int
                        ):
                            raise PingCodeBugSubmissionError(
                                "SCOPE_MISMATCH",
                                "the confirmed screenshot metadata is invalid",
                                recovery="prepare a fresh Bug submission preview",
                            )
                        attachment_payload = {
                            "principal_type": "work_item",
                            "principal_id": remote_id,
                            "title": title,
                            "checksum": checksum,
                            "size": size,
                            "mime_type": "image/png",
                        }
                        attachment_key = "v2:pingcode-attachment:" + _digest(
                            {
                                "project_id": preview.project_id,
                                **attachment_payload,
                            }
                        )
                        try:
                            reserved_attachment = self.database.reserve_idempotency(
                                attachment_key,
                                "upload_pingcode_failure_screenshot_v2",
                                attachment_payload,
                            )
                        except ValueError as exc:
                            raise PingCodeBugSubmissionError(
                                "SCOPE_MISMATCH",
                                "a screenshot idempotency key is bound to different evidence",
                                recovery="inspect the prior attachment and prepare a fresh run",
                            ) from exc
                        if not reserved_attachment:
                            record = self.database.get_idempotency(attachment_key)
                            if record is not None and record.get("status") == "completed":
                                recorded_attachment_id = record.get("response_ref")
                                attached.append(
                                    {
                                        "title": title,
                                        "checksum": checksum,
                                        "remote_attachment_id": recorded_attachment_id,
                                        "state": "already_attached",
                                    }
                                )
                                if (
                                    isinstance(recorded_attachment_id, str)
                                    and PINGCODE_RESOURCE_ID.fullmatch(
                                        recorded_attachment_id
                                    )
                                    is not None
                                ):
                                    inline_screenshots.append((title, content))
                                    inline_attachment_ids.append(recorded_attachment_id)
                            else:
                                recovery_required.append(
                                    {
                                        "case_id": case_id,
                                        "case_title": candidate["case_title"],
                                        "remote_work_item_id": remote_id,
                                        "screenshot": {
                                            "title": title,
                                            "checksum": checksum,
                                            "ref": raw_screenshot.get("ref"),
                                        },
                                        "reason": (
                                            "此前截图上传结果尚不确定; 本地证据仍保留。禁止盲目重试"
                                        ),
                                    }
                                )
                            continue
                        try:
                            attachment_response = await gateway.upload_work_item_attachment(
                                access_token,
                                remote_id,
                                title=title,
                                content=content,
                                mime_type="image/png",
                            )
                            (
                                attachment_id,
                                attachment_title,
                            ) = self._created_attachment_reference(
                                attachment_response,
                                expected_size=size,
                            )
                        except PingCodeError as exc:
                            status = "uncertain" if exc.status_code >= 500 else "failed"
                            self.database.fail_idempotency(
                                attachment_key,
                                status=status,
                            )
                            self.database.audit(
                                trace_id=preview.preview_id,
                                actor="enterprise_application",
                                action="upload_pingcode_failure_screenshot_v2",
                                resource=case_id,
                                outcome="recovery_required",
                            )
                            recovery_required.append(
                                {
                                    "case_id": case_id,
                                    "case_title": candidate["case_title"],
                                    "remote_work_item_id": remote_id,
                                    "screenshot": {
                                        "title": title,
                                        "checksum": checksum,
                                        "ref": raw_screenshot.get("ref"),
                                    },
                                    "reason": "PingCode 截图附件未完成; 本地证据仍保留",
                                    "error": _mapped_remote_error(exc),
                                }
                            )
                            continue
                        except (TypeError, ValueError):
                            self.database.fail_idempotency(
                                attachment_key,
                                status="uncertain",
                            )
                            self.database.audit(
                                trace_id=preview.preview_id,
                                actor="enterprise_application",
                                action="upload_pingcode_failure_screenshot_v2",
                                resource=case_id,
                                outcome="recovery_required",
                            )
                            recovery_required.append(
                                {
                                    "case_id": case_id,
                                    "case_title": candidate["case_title"],
                                    "remote_work_item_id": remote_id,
                                    "screenshot": {
                                        "title": title,
                                        "checksum": checksum,
                                        "ref": raw_screenshot.get("ref"),
                                    },
                                    "reason": (
                                        "PingCode 返回无法确认的截图附件结果; 本地证据仍保留"
                                    ),
                                }
                            )
                            continue
                        self.database.complete_idempotency(
                            attachment_key,
                            attachment_id,
                        )
                        self.database.audit(
                            trace_id=preview.preview_id,
                            actor="enterprise_application",
                            action="upload_pingcode_failure_screenshot_v2",
                            resource=case_id,
                            outcome="attached",
                        )
                        attachment_writes += 1
                        inline_screenshots.append((attachment_title, content))
                        inline_attachment_ids.append(attachment_id)
                        attached.append(
                            {
                                "title": attachment_title,
                                "checksum": checksum,
                                "remote_attachment_id": attachment_id,
                                "state": "attached",
                            }
                        )
                    description_state = "not_applicable"
                    inline_screenshot_count = 0
                    attachment_only_screenshot_count = 0
                    if inline_screenshots:
                        source_description = request.get("description")
                        if not isinstance(source_description, str):
                            raise PingCodeBugSubmissionError(
                                "SCOPE_MISMATCH",
                                "the confirmed Bug description is invalid",
                                recovery="prepare a fresh Bug submission preview",
                            )
                        try:
                            rich_description = self._description_with_inline_screenshots(
                                source_description,
                                inline_screenshots,
                            )
                        except ValueError:
                            description_state = "recovery_required"
                            recovery_required.append(
                                {
                                    "case_id": case_id,
                                    "case_title": candidate["case_title"],
                                    "remote_work_item_id": remote_id,
                                    "attachment_ids": list(inline_attachment_ids),
                                    "reason": (
                                        "PingCode 正文长度不足以安全内嵌截图; 附件已保留"
                                    ),
                                }
                            )
                        else:
                            description_payload = {
                                "project_id": preview.project_id,
                                "work_item_id": remote_id,
                                "attachment_ids": list(inline_attachment_ids),
                                "description_sha256": hashlib.sha256(
                                    rich_description.value.encode("utf-8")
                                ).hexdigest(),
                                "inline_count": rich_description.inline_count,
                                "attachment_only_count": (
                                    rich_description.attachment_only_count
                                ),
                            }
                            description_key = "v2:pingcode-inline-screenshots:" + _digest(
                                description_payload
                            )
                            try:
                                reserved_description = self.database.reserve_idempotency(
                                    description_key,
                                    "embed_pingcode_failure_screenshots_v2",
                                    description_payload,
                                )
                            except ValueError as exc:
                                raise PingCodeBugSubmissionError(
                                    "SCOPE_MISMATCH",
                                    "an inline-screenshot key is bound to different evidence",
                                    recovery=(
                                        "inspect the prior Bug and prepare a fresh submission"
                                    ),
                                ) from exc
                            if not reserved_description:
                                record = self.database.get_idempotency(description_key)
                                if record is not None and record.get("status") == "completed":
                                    description_state = "already_" + rich_description.state
                                    inline_screenshot_count = rich_description.inline_count
                                    attachment_only_screenshot_count = (
                                        rich_description.attachment_only_count
                                    )
                                else:
                                    description_state = "recovery_required"
                                    recovery_required.append(
                                        {
                                            "case_id": case_id,
                                            "case_title": candidate["case_title"],
                                            "remote_work_item_id": remote_id,
                                            "attachment_ids": list(inline_attachment_ids),
                                            "reason": (
                                                "此前正文图片回写结果尚不确定; 禁止盲目重试"
                                            ),
                                        }
                                    )
                            else:
                                try:
                                    update_response = (
                                        await gateway.update_work_item_description(
                                            access_token,
                                            remote_id,
                                            rich_description,
                                        )
                                    )
                                    self._updated_description_reference(update_response)
                                    description_writes += 1
                                    read_response = await gateway.get_work_item(
                                        access_token,
                                        remote_id,
                                    )
                                    if not self._description_preserves_inline_screenshots(
                                        read_response,
                                        rich_description,
                                    ):
                                        raise ValueError(
                                            "PingCode did not preserve the rich-text images"
                                        )
                                except PingCodeError as exc:
                                    status = (
                                        "uncertain" if exc.status_code >= 500 else "failed"
                                    )
                                    self.database.fail_idempotency(
                                        description_key,
                                        status=status,
                                    )
                                    self.database.audit(
                                        trace_id=preview.preview_id,
                                        actor="enterprise_application",
                                        action="embed_pingcode_failure_screenshots_v2",
                                        resource=case_id,
                                        outcome="recovery_required",
                                    )
                                    description_state = "recovery_required"
                                    recovery_required.append(
                                        {
                                            "case_id": case_id,
                                            "case_title": candidate["case_title"],
                                            "remote_work_item_id": remote_id,
                                            "attachment_ids": list(inline_attachment_ids),
                                            "reason": (
                                                "PingCode 正文图片回写未完成; 附件已保留"
                                            ),
                                            "error": _mapped_remote_error(exc),
                                        }
                                    )
                                except (TypeError, ValueError):
                                    self.database.fail_idempotency(
                                        description_key,
                                        status="uncertain",
                                    )
                                    self.database.audit(
                                        trace_id=preview.preview_id,
                                        actor="enterprise_application",
                                        action="embed_pingcode_failure_screenshots_v2",
                                        resource=case_id,
                                        outcome="recovery_required",
                                    )
                                    description_state = "recovery_required"
                                    recovery_required.append(
                                        {
                                            "case_id": case_id,
                                            "case_title": candidate["case_title"],
                                            "remote_work_item_id": remote_id,
                                            "attachment_ids": list(inline_attachment_ids),
                                            "reason": (
                                                "PingCode 返回无法确认的正文图片回写结果; "
                                                "附件已保留"
                                            ),
                                        }
                                    )
                                else:
                                    self.database.complete_idempotency(
                                        description_key,
                                        remote_id,
                                    )
                                    self.database.audit(
                                        trace_id=preview.preview_id,
                                        actor="enterprise_application",
                                        action="embed_pingcode_failure_screenshots_v2",
                                        resource=case_id,
                                        outcome=rich_description.state,
                                    )
                                    description_state = rich_description.state
                                    inline_screenshot_count = rich_description.inline_count
                                    attachment_only_screenshot_count = (
                                        rich_description.attachment_only_count
                                    )
                    created_item["attachments"] = attached
                    created_item["description_state"] = description_state
                    created_item["inline_screenshot_count"] = inline_screenshot_count
                    created_item["attachment_only_screenshot_count"] = (
                        attachment_only_screenshot_count
                    )
                    created.append(created_item)
                for update_candidate in preview.updates:
                    (
                        updated_item,
                        update_recovery,
                        update_attachment_writes,
                        update_description_writes,
                    ) = await self._apply_existing_bug_update(
                        gateway=gateway,
                        access_token=access_token,
                        preview=preview,
                        candidate=update_candidate,
                        prepared_screenshots=prepared_screenshots[
                            update_candidate.case_id
                        ],
                    )
                    updated.append(updated_item)
                    recovery_required.extend(update_recovery)
                    attachment_writes += update_attachment_writes
                    description_writes += update_description_writes
            except PingCodeBugSubmissionError:
                raise
            except PingCodeError as exc:
                code = _mapped_remote_error(exc)
                raise PingCodeBugSubmissionError(
                    code,
                    "PingCode duplicate verification failed before creation",
                    recovery="verify the API permission and prepare a fresh preview",
                ) from exc
            except (TypeError, ValueError) as exc:
                raise PingCodeBugSubmissionError(
                    "REMOTE_ERROR",
                    "PingCode returned an invalid duplicate verification response",
                    recovery="retry after verifying the PingCode search contract",
                ) from exc
            finally:
                await gateway.close()
        result: dict[str, object] = {
            "operation_id": f"submit-{preview.preview_id}",
            "scope_digest": preview.scope_digest,
            "created": created,
            "updated": updated,
            "skipped": skipped,
            "recovery_required": recovery_required,
            "bug_writes": len(created),
            "existing_bug_updates": sum(
                1
                for result_item in updated
                if isinstance(result_item.get("write_count"), int)
                and cast(int, result_item["write_count"]) > 0
            ),
            "attachment_writes": attachment_writes,
            "description_writes": description_writes,
            "pingcode_writes": len(created) + attachment_writes + description_writes,
        }
        _RESULTS[key] = result
        return dict(result)
